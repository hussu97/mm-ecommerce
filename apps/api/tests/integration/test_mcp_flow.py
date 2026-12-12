"""
The MCP server end to end: connect like Claude does, then act as the user.

Real Postgres, real apps. A Claude client registers, the person approves on the
console's consent screen, the client swaps the PKCE-bound code for tokens, and
every tool call runs through the actual admin and register routes as that
person — so these tests are about the promises a mocked database cannot make:

* the connection can do exactly what the user's role allows, on both surfaces,
  and its writes land in the audit log under the user's name;
* a read-only connection cannot write;
* every way a connection should end — disconnecting it, a replayed refresh
  token or code, a password change, deactivation, losing `mcp.connect` — ends it
  on the very next request.
"""

from __future__ import annotations

import base64
import hashlib
import os
import secrets
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.deps import get_db
from app.core.security import create_access_token
from app.main import app as web_app
from app.models.audit_log import AuditLog
from app.models.base import utcnow
from app.models.mcp import McpClient, McpGrant
from app.models.reason import Reason
from app.models.role import Role
from app.models.user import User
from app.services.mcp import dispatch, oauth_service

_DB_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = pytest.mark.skipif(
    not _DB_URL, reason="needs a database — set TEST_DATABASE_URL"
)

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
HOST = "testserver"


@pytest.fixture
async def Session():
    engine = create_async_engine(_DB_URL)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture(autouse=True)
def _wire(Session, monkeypatch):
    """Point both apps' request sessions and the token resolver's side session
    at this test's engine (the module-level engine belongs to another loop)."""

    async def override():
        async with Session() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    pos_app = dispatch._pos_app()
    web_app.dependency_overrides[get_db] = override
    pos_app.dependency_overrides[get_db] = override
    monkeypatch.setattr(oauth_service, "AsyncSessionFactory", Session)
    yield
    web_app.dependency_overrides.pop(get_db, None)
    pos_app.dependency_overrides.pop(get_db, None)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=web_app), base_url=f"http://{HOST}")


@pytest.fixture
async def make_user(Session):
    created: list[uuid.UUID] = []
    roles: list[uuid.UUID] = []

    async def _make(permissions: list[str], *, is_admin: bool = False) -> User:
        tag = uuid.uuid4().hex[:10]
        async with Session() as s:
            role = Role(name=f"mcp-test-{tag}", permissions=permissions)
            s.add(role)
            await s.flush()
            user = User(
                email=f"mcp-{tag}@example.com",
                is_active=True,
                is_staff=True,
                is_admin=is_admin,
                role_id=role.id,
            )
            s.add(user)
            await s.commit()
            created.append(user.id)
            roles.append(role.id)
            return user

    yield _make

    async with Session() as s:
        for model in (AuditLog,):
            await s.execute(model.__table__.delete().where(model.admin_id.in_(created)))
        await s.execute(
            Reason.__table__.delete().where(Reason.name.like("mcp-test-reason-%"))
        )
        await s.execute(
            McpGrant.__table__.delete().where(McpGrant.user_id.in_(created))
        )
        await s.execute(User.__table__.delete().where(User.id.in_(created)))
        await s.execute(Role.__table__.delete().where(Role.id.in_(roles)))
        await s.execute(
            McpClient.__table__.delete().where(McpClient.client_name == "Claude test")
        )
        await s.commit()


def _console(user: User) -> dict[str, str]:
    token = create_access_token(user_id=str(user.id), email=user.email)
    return {"Authorization": f"Bearer {token}"}


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
        .rstrip(b"=")
        .decode()
    )
    return verifier, challenge


async def _register(client: AsyncClient) -> str:
    resp = await client.post(
        "/oauth/register",
        json={"client_name": "Claude test", "redirect_uris": [REDIRECT]},
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["client_id"]


async def _connect(
    client: AsyncClient, user: User, *, allow_write: bool = True
) -> tuple[str, dict]:
    """Register, consent, exchange: what Claude does on 'Connect'."""
    client_id = await _register(client)
    verifier, challenge = _pkce()
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": "xyz",
        "scope": "read write",
        "resource": f"http://{HOST}/mcp",
    }
    preview = await client.get(
        "/api/v1/mcp/authorize", params=params, headers=_console(user)
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["known_client"] is True

    decision = await client.post(
        "/api/v1/mcp/authorize",
        json={**params, "approve": True, "allow_write": allow_write},
        headers=_console(user),
    )
    assert decision.status_code == 200, decision.text
    redirect = urlsplit(decision.json()["redirect_to"])
    query = parse_qs(redirect.query)
    assert query["state"] == ["xyz"]

    token = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": query["code"][0],
            "redirect_uri": REDIRECT,
            "code_verifier": verifier,
            "resource": f"http://{HOST}/mcp",
        },
    )
    assert token.status_code == 200, token.text
    return client_id, token.json()


async def _rpc(client: AsyncClient, access: str, method: str, params=None, *, id=1):
    return await client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {access}"},
    )


async def _tool(client: AsyncClient, access: str, name: str, **arguments) -> dict:
    resp = await _rpc(
        client, access, "tools/call", {"name": name, "arguments": arguments}
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["result"]


def _payload(result: dict) -> dict:
    import json

    return json.loads(result["content"][0]["text"])


# ─── Discovery ────────────────────────────────────────────────────────────────


async def test_an_unauthenticated_request_is_pointed_at_the_metadata():
    async with _client() as client:
        resp = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"}
        )
        assert resp.status_code == 401
        challenge = resp.headers["www-authenticate"]
        assert (
            f'resource_metadata="http://{HOST}/.well-known/oauth-protected-resource/mcp"'
            in challenge
        )
        # No credentials is first contact, not an error (RFC 6750 §3.1).
        assert "error=" not in challenge

        bogus = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={"Authorization": "Bearer mmat_not-a-token"},
        )
        assert bogus.status_code == 401
        assert 'error="invalid_token"' in bogus.headers["www-authenticate"]

        prm = (await client.get("/.well-known/oauth-protected-resource/mcp")).json()
        assert prm["resource"] == f"http://{HOST}/mcp"
        assert prm["authorization_servers"] == [f"http://{HOST}"]

        asm = (await client.get("/.well-known/oauth-authorization-server")).json()
        assert asm["issuer"] == f"http://{HOST}"
        assert asm["authorization_endpoint"].endswith("/mcp/authorize")
        assert asm["code_challenge_methods_supported"] == ["S256"]
        assert asm["registration_endpoint"] == f"http://{HOST}/oauth/register"


async def test_registration_refuses_a_plain_http_redirect_off_this_machine():
    async with _client() as client:
        resp = await client.post(
            "/oauth/register", json={"redirect_uris": ["http://evil.example/cb"]}
        )
        assert resp.status_code == 400
        assert resp.json()["error"] == "invalid_redirect_uri"


# ─── Acting as the user ───────────────────────────────────────────────────────


async def test_a_connection_acts_as_its_user_on_both_surfaces(make_user, Session):
    user = await make_user(
        ["mcp.connect", "admin.settings.manage", "pos.register.access"]
    )
    async with _client() as client:
        _, tokens = await _connect(client, user)
        access = tokens["access_token"]

        init = await _rpc(
            client,
            access,
            "initialize",
            {"protocolVersion": "2025-06-18", "capabilities": {}},
        )
        assert init.json()["result"]["protocolVersion"] == "2025-06-18"
        listed = await _rpc(client, access, "tools/list")
        assert {t["name"] for t in listed.json()["result"]["tools"]} == {
            "whoami",
            "search_operations",
            "describe_operation",
            "api_get",
            "api_mutate",
        }

        me = _payload(await _tool(client, access, "whoami"))
        assert me["user"]["email"] == user.email
        assert me["connection"]["can_make_changes"] is True

        # The register app answers as this person, through its own route.
        perms = await _tool(
            client, access, "api_get", surface="pos", path="/staff/me/permissions"
        )
        assert perms["isError"] is False
        assert "admin.settings.manage" in _payload(perms)["body"]
        # The full URL path works too: the prefix is dropped once, not doubled.
        prefixed = await _tool(
            client,
            access,
            "api_get",
            surface="pos",
            path="/api/v1/staff/me/permissions",
        )
        assert prefixed["isError"] is False, prefixed
        # An encoded slash cannot smuggle a second route past the one approved.
        smuggled = await _tool(
            client,
            access,
            "api_get",
            surface="admin",
            path="/orders/..%2F..%2Fauth%2Fme",
        )
        assert smuggled["isError"] is True
        assert "plain path" in smuggled["content"][0]["text"]

        # A route the role does not cover is refused by the route itself.
        denied = await _tool(
            client, access, "api_get", surface="admin", path="/audit-logs"
        )
        assert denied["isError"] is True
        assert _payload(denied)["status"] == 403

        # A write goes through the console's route and is audited under the user.
        name = f"mcp-test-reason-{uuid.uuid4().hex[:8]}"
        created = await _tool(
            client,
            access,
            "api_mutate",
            surface="admin",
            method="POST",
            path="/reasons",
            body={"name": name, "type": "void_return"},
        )
        assert created["isError"] is False, created
        assert _payload(created)["status"] == 201

        found = await _tool(client, access, "search_operations", query="reasons")
        paths = {
            (o["surface"], o["method"], o["path"])
            for o in _payload(found)["operations"]
        }
        assert ("admin", "POST", "/reasons") in paths
        described = _payload(
            await _tool(
                client,
                access,
                "describe_operation",
                surface="admin",
                method="POST",
                path="/reasons",
            )
        )
        assert described["request_body"]["schema"]["title"] == "ReasonCreate"

    async with Session() as s:
        audit = (
            await s.execute(
                select(AuditLog).where(
                    AuditLog.admin_id == user.id, AuditLog.entity_type == "reason"
                )
            )
        ).scalar_one()
        assert audit.admin_email == user.email


async def test_credential_and_consent_routes_are_out_of_reach(make_user):
    user = await make_user(["mcp.connect"], is_admin=True)
    async with _client() as client:
        _, tokens = await _connect(client, user)
        result = await _tool(
            client,
            tokens["access_token"],
            "api_mutate",
            surface="admin",
            method="POST",
            path="/mcp/authorize",
            body={},
        )
        assert result["isError"] is True
        assert "not available over MCP" in _payload(result)["error"]


async def test_a_read_only_connection_cannot_write(make_user):
    user = await make_user(["mcp.connect", "admin.settings.manage"])
    async with _client() as client:
        _, tokens = await _connect(client, user, allow_write=False)
        assert tokens["scope"] == "read"
        result = await _tool(
            client,
            tokens["access_token"],
            "api_mutate",
            surface="admin",
            method="POST",
            path="/reasons",
            body={"name": "mcp-test-reason-never", "type": "void_return"},
        )
        assert result["isError"] is True
        assert "read-only" in _payload(result)["error"]


async def test_without_mcp_connect_there_is_no_yes(make_user):
    user = await make_user(["orders.read"])
    async with _client() as client:
        client_id = await _register(client)
        _, challenge = _pkce()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        preview = await client.get(
            "/api/v1/mcp/authorize", params=params, headers=_console(user)
        )
        assert preview.json()["can_connect"] is False
        approve = await client.post(
            "/api/v1/mcp/authorize",
            json={**params, "approve": True},
            headers=_console(user),
        )
        assert approve.status_code == 403
        deny = await client.post(
            "/api/v1/mcp/authorize",
            json={**params, "approve": False},
            headers=_console(user),
        )
        assert "error=access_denied" in deny.json()["redirect_to"]


# ─── Ending a connection ──────────────────────────────────────────────────────


async def test_refresh_rotates_and_a_replayed_refresh_token_ends_the_connection(
    make_user,
):
    user = await make_user(["mcp.connect"])
    async with _client() as client:
        client_id, first = await _connect(client, user)
        rotated = await client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": first["refresh_token"],
            },
        )
        assert rotated.status_code == 200
        second = rotated.json()
        assert (await _rpc(client, first["access_token"], "ping")).status_code == 401
        assert (await _rpc(client, second["access_token"], "ping")).status_code == 200

        replay = await client.post(
            "/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": first["refresh_token"],
            },
        )
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"
        # The legitimate holder of the newer pair is cut off too.
        assert (await _rpc(client, second["access_token"], "ping")).status_code == 401


async def test_a_wrong_verifier_or_a_replayed_code_gets_nothing(make_user):
    user = await make_user(["mcp.connect"])
    async with _client() as client:
        client_id = await _register(client)
        verifier, challenge = _pkce()
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": REDIRECT,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        decision = await client.post(
            "/api/v1/mcp/authorize",
            json={**params, "approve": True},
            headers=_console(user),
        )
        code = parse_qs(urlsplit(decision.json()["redirect_to"]).query)["code"][0]
        exchange = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": REDIRECT,
        }
        wrong = await client.post(
            "/oauth/token", data={**exchange, "code_verifier": "x" * 50}
        )
        assert wrong.json()["error"] == "invalid_grant"

        good = await client.post(
            "/oauth/token", data={**exchange, "code_verifier": verifier}
        )
        assert good.status_code == 200
        again = await client.post(
            "/oauth/token", data={**exchange, "code_verifier": verifier}
        )
        assert again.json()["error"] == "invalid_grant"
        # The replay revoked what the first exchange produced.
        assert (
            await _rpc(client, good.json()["access_token"], "ping")
        ).status_code == 401


@pytest.mark.parametrize(
    "change", ["disconnect", "password", "deactivate", "permission"]
)
async def test_each_way_a_connection_ends(make_user, Session, change):
    user = await make_user(["mcp.connect"])
    async with _client() as client:
        _, tokens = await _connect(client, user)
        access = tokens["access_token"]
        assert (await _rpc(client, access, "ping")).status_code == 200

        if change == "disconnect":
            listed = await client.get("/api/v1/mcp/connections", headers=_console(user))
            [connection] = listed.json()
            gone = await client.delete(
                f"/api/v1/mcp/connections/{connection['id']}", headers=_console(user)
            )
            assert gone.status_code == 204
        else:
            async with Session() as s:
                row = await s.get(User, user.id)
                if change == "password":
                    row.password_changed_at = utcnow() + timedelta(seconds=1)
                elif change == "deactivate":
                    row.is_active = False
                else:
                    role = await s.get(Role, row.role_id)
                    role.permissions = []
                await s.commit()

        assert (await _rpc(client, access, "ping")).status_code == 401
