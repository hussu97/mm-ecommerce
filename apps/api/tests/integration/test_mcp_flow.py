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

import asyncio
import base64
import hashlib
import os
import secrets
import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.core.deps import get_db
from app.core.limiter import limiter
from app.core.security import create_access_token
from app.main import app as web_app
from app.models.audit_log import AuditLog
from app.models.base import utcnow
from app.models.mcp import McpClient, McpGrant, McpSpentRefreshToken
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
    # The registration and token limits are per address, and every test here
    # registers from the same one: start each test with fresh counters.
    limiter.reset()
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
            McpClient.__table__.delete().where(
                McpClient.client_name.like("Claude test%")
            )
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
    assert preview.json()["redirect_kind"] == "claude"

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


async def _refresh(client: AsyncClient, client_id: str, token: str):
    return await client.post(
        "/oauth/token",
        data={
            "grant_type": "refresh_token",
            "client_id": client_id,
            "refresh_token": token,
        },
    )


async def _age_spent_tokens(Session, seconds: int) -> None:
    """Move every spent-token stamp back, as if the grace window had passed."""
    async with Session() as s:
        await s.execute(
            update(McpSpentRefreshToken).values(
                spent_at=McpSpentRefreshToken.spent_at - timedelta(seconds=seconds)
            )
        )
        await s.commit()


async def test_refresh_rotates_and_a_replayed_refresh_token_ends_the_connection(
    make_user, Session
):
    user = await make_user(["mcp.connect"])
    async with _client() as client:
        client_id, first = await _connect(client, user)
        rotated = await _refresh(client, client_id, first["refresh_token"])
        assert rotated.status_code == 200
        second = rotated.json()
        assert (await _rpc(client, first["access_token"], "ping")).status_code == 401
        assert (await _rpc(client, second["access_token"], "ping")).status_code == 200

        # Straight away it is a duplicate (a retry, two workers): refused, but
        # the connection the winner holds keeps working (RFC 9700 §4.14.2).
        duplicate = await _refresh(client, client_id, first["refresh_token"])
        assert duplicate.json()["error"] == "invalid_grant"
        assert (await _rpc(client, second["access_token"], "ping")).status_code == 200

        # After the grace window it can only be a copy: the connection ends.
        await _age_spent_tokens(Session, 60)
        replay = await _refresh(client, client_id, first["refresh_token"])
        assert replay.status_code == 400
        assert replay.json()["error"] == "invalid_grant"
        assert (await _rpc(client, second["access_token"], "ping")).status_code == 401


async def test_a_token_spent_several_rotations_ago_still_ends_the_connection(
    make_user, Session
):
    """A thief who rotates a stolen token twice must not make the original
    harmless — every spent token is remembered, not just the last one."""
    user = await make_user(["mcp.connect"])
    async with _client() as client:
        client_id, first = await _connect(client, user)
        second = (await _refresh(client, client_id, first["refresh_token"])).json()
        third = (await _refresh(client, client_id, second["refresh_token"])).json()
        await _age_spent_tokens(Session, 60)
        await _refresh(client, client_id, first["refresh_token"])
        assert (await _rpc(client, third["access_token"], "ping")).status_code == 401


async def test_two_refreshes_at_once_do_not_end_the_connection(make_user):
    user = await make_user(["mcp.connect"])
    async with _client() as client:
        client_id, first = await _connect(client, user)
        a, b = await asyncio.gather(
            _refresh(client, client_id, first["refresh_token"]),
            _refresh(client, client_id, first["refresh_token"]),
        )
        winners = [r for r in (a, b) if r.status_code == 200]
        assert len(winners) == 1
        access = winners[0].json()["access_token"]
        assert (await _rpc(client, access, "ping")).status_code == 200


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

        if change in ("deactivate", "permission"):
            # Ended, not paused: giving the access back does not revive it.
            async with Session() as s:
                row = await s.get(User, user.id)
                row.is_active = True
                role = await s.get(Role, row.role_id)
                role.permissions = ["mcp.connect"]
                await s.commit()
            assert (await _rpc(client, access, "ping")).status_code == 401


# ─── Through the console's own routes ─────────────────────────────────────────


async def test_console_edits_that_take_access_away_end_the_connection(
    make_user, Session
):
    """The routes an admin actually uses: a password set from Staff, an account
    switched off by edit, a role losing `mcp.connect` — each ends the grant for
    good, so turning the access back on does not revive it."""
    admin = await make_user(["admin.users.manage", "mcp.connect"])
    async with _client() as client:
        for change in ("password", "deactivate", "role"):
            victim = await make_user(["mcp.connect"])
            client_id, tokens = await _connect(client, victim)
            access = tokens["access_token"]
            assert (await _rpc(client, access, "ping")).status_code == 200

            if change == "password":
                resp = await client.put(
                    f"/api/v1/staff/{victim.id}",
                    json={"password": "a-new-password-1"},
                    headers=_console(admin),
                )
            elif change == "deactivate":
                resp = await client.put(
                    f"/api/v1/staff/{victim.id}",
                    json={"is_active": False},
                    headers=_console(admin),
                )
            else:
                resp = await client.put(
                    f"/api/v1/roles/{victim.role_id}",
                    json={"permissions": []},
                    headers=_console(admin),
                )
            assert resp.status_code == 200, (change, resp.text)
            assert (await _rpc(client, access, "ping")).status_code == 401, change
            refreshed = await _refresh(client, client_id, tokens["refresh_token"])
            assert refreshed.status_code == 400, change

            async with Session() as s:
                row = await s.get(User, victim.id)
                row.is_active = True
                role = await s.get(Role, row.role_id)
                role.permissions = ["mcp.connect"]
                await s.commit()
            assert (await _rpc(client, access, "ping")).status_code == 401, change


async def test_a_connection_cannot_set_passwords_pins_or_pairing_codes(
    make_user, Session
):
    """What those mint outlives a revoked connection, so they stay with a
    person — and what an app does is labelled as such in the audit trail."""
    admin = await make_user(
        ["admin.users.manage", "admin.devices.manage", "mcp.connect"]
    )
    victim = await make_user([])
    async with _client() as client:
        _, tokens = await _connect(client, admin)
        access = tokens["access_token"]

        for body in ({"password": "chosen-by-the-app-1"}, {"pin": "4321"}):
            refused = await _tool(
                client,
                access,
                "api_mutate",
                surface="admin",
                method="PUT",
                path=f"/staff/{victim.id}",
                body=body,
            )
            assert refused["isError"] is True
            assert _payload(refused)["status"] == 403

        # The same edit without a credential goes through, and the audit row
        # says an app made it.
        renamed = await _tool(
            client,
            access,
            "api_mutate",
            surface="admin",
            method="PUT",
            path=f"/staff/{victim.id}",
            body={"display_name": "Renamed by Claude"},
        )
        assert renamed["isError"] is False, renamed
        async with Session() as s:
            row = (
                (
                    await s.execute(
                        select(AuditLog)
                        .where(
                            AuditLog.entity_id == str(victim.id),
                            AuditLog.admin_id == admin.id,
                        )
                        .order_by(AuditLog.created_at.desc())
                    )
                )
                .scalars()
                .first()
            )
        assert row is not None
        assert row.changes["via"] == "mcp:Claude test"

        pairing = await _tool(
            client,
            access,
            "api_mutate",
            surface="admin",
            method="POST",
            path=f"/devices/{uuid.uuid4()}/pairing-code",
        )
        assert _payload(pairing)["status"] == 403


async def test_a_code_approved_before_a_password_change_cannot_be_exchanged(
    make_user, Session
):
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
            "scope": "read",
        }
        decision = await client.post(
            "/api/v1/mcp/authorize",
            json={**params, "approve": True, "allow_write": True},
            headers=_console(user),
        )
        query = parse_qs(urlsplit(decision.json()["redirect_to"]).query)
        # RFC 9207: the response names the issuer.
        assert query["iss"] == [f"http://{HOST}"]
        async with Session() as s:
            row = await s.get(User, user.id)
            row.password_changed_at = utcnow() + timedelta(seconds=1)
            await s.commit()
        token = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": query["code"][0],
                "redirect_uri": REDIRECT,
                "code_verifier": verifier,
            },
        )
        assert token.json()["error"] == "invalid_grant"


async def test_grants_are_audience_bound_and_scoped_to_what_was_asked(
    make_user, Session
):
    user = await make_user(["mcp.connect"])
    async with _client() as client:
        client_id = await _register(client)
        _, challenge = _pkce()
        foreign = await client.get(
            "/api/v1/mcp/authorize",
            params={
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": REDIRECT,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": "https://elsewhere.example/mcp",
            },
            headers=_console(user),
        )
        assert foreign.status_code == 400

        _, tokens = await _connect(client, user)
        async with Session() as s:
            grant = (
                await s.execute(select(McpGrant).where(McpGrant.user_id == user.id))
            ).scalar_one()
        assert grant.resource == f"http://{HOST}/mcp"
        # Presented to a different host, the token is not for that server.
        elsewhere = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
            headers={
                "Authorization": f"Bearer {tokens['access_token']}",
                "Host": "other.example",
            },
        )
        assert elsewhere.status_code in (400, 401)


async def test_the_register_surface_needs_register_access(make_user):
    user = await make_user(["mcp.connect", "admin.settings.manage"])
    async with _client() as client:
        _, tokens = await _connect(client, user)
        refused = await _tool(
            client,
            tokens["access_token"],
            "api_get",
            surface="pos",
            path="/staff/me/permissions",
        )
        assert refused["isError"] is True
        assert "pos.register.access" in refused["content"][0]["text"]


async def test_transport_rules(make_user):
    user = await make_user(["mcp.connect"])
    async with _client() as client:
        _, tokens = await _connect(client, user)
        auth = {"Authorization": f"Bearer {tokens['access_token']}"}
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

        bad_version = await client.post(
            "/mcp", json=ping, headers={**auth, "MCP-Protocol-Version": "1999-01-01"}
        )
        assert bad_version.status_code == 400

        no_batches = await client.post(
            "/mcp",
            json=[ping],
            headers={**auth, "MCP-Protocol-Version": "2025-06-18"},
        )
        assert no_batches.status_code == 400
        assert (await client.post("/mcp", json=[], headers=auth)).status_code == 400
        too_many = await client.post("/mcp", json=[ping] * 21, headers=auth)
        assert too_many.status_code == 400
        legacy = await client.post("/mcp", json=[ping, ping], headers=auth)
        assert legacy.status_code == 200 and len(legacy.json()) == 2

        foreign = await client.post(
            "/mcp", json=ping, headers={**auth, "Origin": "https://evil.example"}
        )
        assert foreign.status_code == 403

        no_method = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 5}, headers=auth
        )
        assert no_method.json()["error"]["code"] == -32600
        bad_name = await _rpc(
            client, tokens["access_token"], "tools/call", {"name": ["x"]}
        )
        assert bad_name.json()["error"]["code"] == -32602


async def test_registration_is_forgiving_about_auth_method_and_names(make_user):
    user = await make_user(["mcp.connect", "pos.register.access"])
    async with _client() as client:
        resp = await client.post(
            "/oauth/register",
            json={
                "client_name": "Claude test",
                "redirect_uris": [REDIRECT],
                "token_endpoint_auth_method": "client_secret_post",
            },
        )
        assert resp.status_code == 201
        assert resp.json()["token_endpoint_auth_method"] == "none"

        # A non-ASCII client name must not break the calls made in its name.
        async with oauth_service.AsyncSessionFactory() as s:
            await s.execute(
                update(McpClient)
                .where(McpClient.client_id == resp.json()["client_id"])
                .values(client_name="Claude test für Desktop")
            )
            await s.commit()
        _, tokens = await _connect(client, user)
        async with oauth_service.AsyncSessionFactory() as s:
            await s.execute(
                update(McpClient)
                .where(McpClient.client_name == "Claude test")
                .values(client_name="Claude test für Desktop")
            )
            await s.commit()
        ok = await _tool(
            client,
            tokens["access_token"],
            "api_get",
            surface="pos",
            path="/staff/me/permissions",
        )
        assert ok["isError"] is False, ok
