"""
The MCP server's OAuth 2.1 authorization server.

The shape is the one the MCP authorization spec asks for, so a Claude client
connects from nothing but the server URL:

1. The client reads `/.well-known/oauth-protected-resource`, then the
   authorization server metadata, and registers itself (RFC 7591). Registering
   grants nothing — it only records where codes may be delivered.
2. It opens the authorization endpoint, which is the **admin console's**
   consent page. Signing in there is whatever the console already does
   (password, passkey), so there is no second login to secure. "Allow" mints a
   one-time code bound to the user, the redirect URI and the PKCE challenge.
3. It exchanges the code (with the PKCE verifier) for an opaque access token
   and a refresh token. Refresh rotates both; presenting *any* spent refresh
   token of a connection revokes it, as `/auth/refresh` revokes a token family.

Public clients only (`token_endpoint_auth_method=none`) and S256 only: an MCP
client is a desktop app, a CLI or a hosted connector, none of which can keep a
client secret, so PKCE is what binds the code to the client that asked for it.

Every check that decides whether a token is still good is made on every
request, against the live user row: active, staff, holding `mcp.connect`, and
no password change since the connection was made. A connection that fails one
is revoked, not paused: restoring the access later does not bring it back.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import logging
import re
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import urlencode, urlsplit, urlunsplit

from sqlalchemy import delete, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.database import AsyncSessionFactory
from app.models.base import utcnow
from app.models.mcp import (
    McpAuthorizationCode,
    McpClient,
    McpGrant,
    McpSpentRefreshToken,
)
from app.models.user import User

__all__ = [
    "ACCESS_TOKEN_TTL",
    "AuthorizationRequest",
    "CONNECT_PERMISSION",
    "OAuthError",
    "Principal",
    "TokenPair",
    "approve",
    "deny_redirect",
    "end_grants_not_permitted",
    "exchange_code",
    "redirect_kind",
    "list_connections",
    "refresh",
    "register_client",
    "resolve_access_token",
    "revoke_connection",
    "revoke_token",
    "user_may_connect",
    "validate_authorization_request",
]

logger = logging.getLogger("mm.mcp.oauth")

#: The permission a role needs before Claude may act as its holder.
CONNECT_PERMISSION = "mcp.connect"

#: An hour: long enough that a conversation is not interrupted by a refresh,
#: short enough that a copied token is soon worthless on its own.
ACCESS_TOKEN_TTL = timedelta(hours=1)
#: Sliding — every refresh extends it. A connection nobody uses for a month
#: ends by itself; one in daily use lasts until revoked.
REFRESH_TOKEN_TTL = timedelta(days=30)
#: The consent page hands the code straight back to the client, which exchanges
#: it within seconds. Minutes is generous.
CODE_TTL = timedelta(minutes=5)

#: Registration is open, so a row is the one thing an anonymous caller can make
#: the server keep. Claude registers one redirect URI; a handful is plenty.
MAX_REDIRECT_URIS = 5
MAX_REDIRECT_URI_LENGTH = 500
MAX_CLIENT_NAME_LENGTH = 200
#: A registration nobody went on to use is deleted after this long.
UNUSED_CLIENT_TTL = timedelta(days=1)
#: Registrations accepted per hour across all callers, on top of the per-IP
#: rate limit — a ceiling on what a flood of addresses can make the table hold.
MAX_REGISTRATIONS_PER_HOUR = 500
#: A client that refreshes twice at once (a retry after a lost response, two
#: workers) presents the same token twice. Within this window the second
#: attempt is refused without revoking the connection (RFC 9700 §4.14.2);
#: after it, a spent token can only be a stolen copy.
REFRESH_REUSE_GRACE = timedelta(seconds=30)
#: Ended connections are kept this long for the console's history, then purged.
ENDED_GRANT_RETENTION = timedelta(days=30)
#: RFC 7636 §4.1: 43–128 unreserved characters.
_VERIFIER = re.compile(r"[A-Za-z0-9\-._~]{43,128}")
#: How stale `last_used_at` may get before a request rewrites it.
LAST_USED_REFRESH = timedelta(minutes=1)

#: Redirect hosts that are Claude's own. Any other host is allowed — dynamic
#: registration is open by design — but the consent page warns about it, since
#: the redirect host is the one fact that decides who receives the code.
_CLAUDE_HOSTS = frozenset({"claude.ai", "claude.com"})


class OAuthError(Exception):
    """An OAuth protocol error, rendered as `{error, error_description}`.

    Not an `AppError`: RFC 6749 §5.2 and RFC 7591 §3.2.2 fix the wire format of
    these errors, and every OAuth client parses `error` — the `{detail}` body
    `AppError` renders would read as an unknown failure. The OAuth router turns
    this into its RFC response; nothing else should catch it.
    """

    def __init__(self, error: str, description: str, *, status_code: int = 400):
        self.error = error
        self.description = description
        self.status_code = status_code
        super().__init__(f"{error}: {description}")

    def as_body(self) -> dict[str, str]:
        return {"error": self.error, "error_description": self.description}


@dataclass(frozen=True)
class TokenPair:
    access_token: str
    refresh_token: str
    expires_in: int
    scope: str

    def as_body(self) -> dict[str, object]:
        return {
            "access_token": self.access_token,
            "token_type": "Bearer",
            "expires_in": self.expires_in,
            "refresh_token": self.refresh_token,
            "scope": self.scope,
        }


@dataclass(frozen=True)
class Principal:
    """Who an MCP request acts for, resolved from its bearer token."""

    user: User
    grant: McpGrant
    client_name: str


@dataclass(frozen=True)
class AuthorizationRequest:
    """The authorization-endpoint parameters, as the consent page relays them."""

    response_type: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    code_challenge_method: str
    state: str | None = None
    scope: str | None = None
    resource: str | None = None


# ─── Tokens ───────────────────────────────────────────────────────────────────


def hash_token(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _new_token(prefix: str, nbytes: int) -> str:
    return prefix + secrets.token_urlsafe(nbytes)


def _s256(verifier: str) -> str:
    """The S256 challenge for a verifier already checked against `_VERIFIER`."""
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _mint_pair(grant: McpGrant, now: datetime) -> TokenPair:
    """Put a fresh access/refresh pair on *grant* and return the raw values."""
    access = _new_token("mmat_", 32)
    refresh_raw = _new_token("mmrt_", 48)
    grant.access_token_hash = hash_token(access)
    grant.access_expires_at = now + ACCESS_TOKEN_TTL
    grant.refresh_token_hash = hash_token(refresh_raw)
    grant.refresh_expires_at = now + REFRESH_TOKEN_TTL
    return TokenPair(
        access_token=access,
        refresh_token=refresh_raw,
        expires_in=int(ACCESS_TOKEN_TTL.total_seconds()),
        scope=grant.scope,
    )


# ─── Who may connect ──────────────────────────────────────────────────────────


def user_may_connect(user: User) -> bool:
    """Whether Claude may act as *user* right now.

    Staff-only like the register (a storefront customer has nothing here to
    reach), and gated on a permission so the owner decides who is opted in.
    """
    return bool(
        user.is_active
        and (user.is_staff or user.is_admin)
        and user.can(CONNECT_PERMISSION)
    )


def _grant_outlived_password(grant: McpGrant, user: User) -> bool:
    """A password change ends every connection made before it — the same rule
    that ends every console session (`deps._issued_before_password_change`)."""
    changed = user.password_changed_at
    return changed is not None and grant.created_at < changed


def _grant_still_good(grant: McpGrant, user: User | None) -> bool:
    return (
        user is not None
        and user_may_connect(user)
        and not _grant_outlived_password(grant, user)
    )


async def end_grants_not_permitted(
    db: AsyncSession,
    *,
    user_ids: list[uuid.UUID] | None = None,
    role_id: uuid.UUID | None = None,
) -> int:
    """Revoke the live connections of these users (or of everyone holding this
    role) that no longer qualify. Called by the routes that change what
    qualifies — a staff edit, a deactivation, a role's permissions — so that
    taking access away ends a connection instead of pausing it until the access
    is restored. Returns how many ended."""
    if not user_ids and role_id is None:
        return 0
    stmt = (
        select(McpGrant, User)
        .join(User, User.id == McpGrant.user_id)
        .where(McpGrant.revoked_at.is_(None))
        .options(joinedload(User.role))
    )
    stmt = (
        stmt.where(User.role_id == role_id)
        if role_id is not None
        else stmt.where(User.id.in_(user_ids or []))
    )
    now = utcnow()
    ended = 0
    for grant, user in (await db.execute(stmt)).unique().all():
        if not _grant_still_good(grant, user):
            grant.revoked_at = now
            ended += 1
    if ended:
        await db.flush()
        logger.info("Ended %d MCP connection(s) that no longer qualify", ended)
    return ended


# ─── Clients ──────────────────────────────────────────────────────────────────


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def validate_redirect_uri(uri: str) -> None:
    """HTTPS anywhere, or plain HTTP to this machine (a CLI's local listener,
    RFC 8252 §7.3). No fragments, no userinfo, nothing else."""
    if not isinstance(uri, str) or not uri or len(uri) > MAX_REDIRECT_URI_LENGTH:
        raise OAuthError("invalid_redirect_uri", "A redirect URI is empty or too long")
    parts = urlsplit(uri)
    if parts.fragment or "@" in parts.netloc:
        raise OAuthError(
            "invalid_redirect_uri", f"Redirect URI {uri!r} may not carry a fragment"
        )
    if parts.scheme == "https" and parts.hostname:
        return
    if parts.scheme == "http" and _is_loopback(parts.hostname):
        return
    raise OAuthError(
        "invalid_redirect_uri",
        f"Redirect URI {uri!r} must be https, or http to localhost",
    )


def _redirect_matches(registered: str, presented: str) -> bool:
    """Exact match — except that a loopback redirect may use any port, because a
    native client binds whichever one is free at the time (RFC 8252 §7.3)."""
    if registered == presented:
        return True
    a, b = urlsplit(registered), urlsplit(presented)
    if a.scheme != "http" or b.scheme != "http":
        return False
    if not (_is_loopback(a.hostname) and a.hostname == b.hostname):
        return False
    return (a.path, a.query) == (b.path, b.query)


RedirectKind = Literal["claude", "this_computer", "other"]


def redirect_kind(uri: str) -> RedirectKind:
    """Who receives the code, for the consent screen.

    ``this_computer`` is kept apart from ``claude`` on purpose: a loopback
    redirect is what Claude Code uses, but it is equally what any program on
    the person's machine would use, and the name it registered proves nothing.
    """
    host = urlsplit(uri).hostname or ""
    if host in _CLAUDE_HOSTS:
        return "claude"
    if _is_loopback(host):
        return "this_computer"
    return "other"


async def register_client(
    db: AsyncSession, *, client_name: str | None, redirect_uris: object
) -> McpClient:
    if not isinstance(redirect_uris, list) or not redirect_uris:
        raise OAuthError(
            "invalid_redirect_uri", "At least one redirect URI is required"
        )
    if len(redirect_uris) > MAX_REDIRECT_URIS:
        raise OAuthError(
            "invalid_client_metadata",
            f"At most {MAX_REDIRECT_URIS} redirect URIs may be registered",
        )
    for uri in redirect_uris:
        validate_redirect_uri(uri)
    now = utcnow()
    # Registrations nobody went on to use: no code was ever minted for them.
    # (A client with a connection always has the code that made it, until the
    # code is purged a day after expiry; by then the grant references it.)
    await db.execute(
        delete(McpClient).where(
            McpClient.created_at < now - UNUSED_CLIENT_TTL,
            ~exists().where(McpGrant.client_pk == McpClient.id),
            ~exists().where(McpAuthorizationCode.client_pk == McpClient.id),
        )
    )
    recent = (
        await db.execute(
            select(func.count())
            .select_from(McpClient)
            .where(McpClient.created_at > now - timedelta(hours=1))
        )
    ).scalar_one()
    if recent >= MAX_REGISTRATIONS_PER_HOUR:
        raise OAuthError(
            "temporarily_unavailable",
            "Too many registrations right now; try again later",
            status_code=429,
        )
    name = (client_name or "").strip()[:MAX_CLIENT_NAME_LENGTH] or "MCP client"
    client = McpClient(
        id=uuid.uuid4(),
        client_id="mcp_" + secrets.token_urlsafe(24),
        client_name=name,
        redirect_uris=list(dict.fromkeys(redirect_uris)),
        created_at=now,
    )
    db.add(client)
    await db.flush()
    return client


async def _get_client(db: AsyncSession, client_id: str | None) -> McpClient | None:
    if not client_id:
        return None
    return (
        await db.execute(select(McpClient).where(McpClient.client_id == client_id))
    ).scalar_one_or_none()


# ─── Authorization (the consent page) ─────────────────────────────────────────


async def validate_authorization_request(
    db: AsyncSession, req: AuthorizationRequest, *, resource_url: str
) -> McpClient:
    """Check everything the consent page is about to act on.

    Errors are raised as `OAuthError` rather than redirected back to the
    client: the consent page shows them to the person who opened it, and a
    request that names an unknown client or an unregistered redirect URI must
    never be redirected anywhere (RFC 6749 §4.1.2.1).
    """
    client = await _get_client(db, req.client_id)
    if client is None:
        raise OAuthError("invalid_client", "This application is not registered")
    if not any(_redirect_matches(r, req.redirect_uri) for r in client.redirect_uris):
        raise OAuthError(
            "invalid_request", "The redirect URI is not registered for this application"
        )
    if req.response_type != "code":
        raise OAuthError("unsupported_response_type", "Only response_type=code")
    if req.code_challenge_method != "S256" or not req.code_challenge:
        raise OAuthError("invalid_request", "PKCE with S256 is required")
    if not (43 <= len(req.code_challenge) <= 128):
        raise OAuthError("invalid_request", "The PKCE code challenge is malformed")
    if req.resource and not _same_resource(req.resource, resource_url):
        # RFC 8707: this server issues tokens for its own MCP endpoint only.
        raise OAuthError("invalid_target", "Tokens here are only for this server")
    return client


def _same_resource(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")


def write_requested(scope: str | None) -> bool:
    """Whether the client asked for changes. No scope at all means "whatever
    the server offers", which is both."""
    words = set((scope or "").split())
    return not words or "write" in words


def _redirect_with(redirect_uri: str, params: dict[str, str | None]) -> str:
    parts = urlsplit(redirect_uri)
    extra = urlencode({k: v for k, v in params.items() if v is not None})
    query = f"{parts.query}&{extra}" if parts.query else extra
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def deny_redirect(req: AuthorizationRequest, *, issuer: str) -> str:
    return _redirect_with(
        req.redirect_uri,
        {
            "error": "access_denied",
            "error_description": "The user declined",
            "state": req.state,
            "iss": issuer,
        },
    )


async def approve(
    db: AsyncSession,
    *,
    user: User,
    client: McpClient,
    req: AuthorizationRequest,
    allow_write: bool,
    issuer: str,
    resource_url: str,
) -> str:
    """Mint the one-time code and return where to send the browser.

    The response names the issuer (RFC 9207), so a client talking to several
    authorization servers can tell a code from this one from a mixed-up one."""
    if not user_may_connect(user):
        raise OAuthError("access_denied", "This account may not connect Claude")
    now = utcnow()
    # Opportunistic cleanup, the `_delete_expired_webauthn_challenges` way: the
    # table only ever holds a few minutes of codes.
    await db.execute(
        delete(McpAuthorizationCode).where(
            McpAuthorizationCode.expires_at < now - timedelta(days=1)
        )
    )
    raw_code = secrets.token_urlsafe(32)
    db.add(
        McpAuthorizationCode(
            id=uuid.uuid4(),
            code_hash=hash_token(raw_code),
            client_pk=client.id,
            user_id=user.id,
            redirect_uri=req.redirect_uri,
            code_challenge=req.code_challenge,
            scope="read write" if allow_write else "read",
            # Always bound to this server's MCP endpoint, asked or not, so the
            # endpoint's audience check is never skipped (RFC 8707).
            resource=resource_url,
            expires_at=now + CODE_TTL,
            created_at=now,
        )
    )
    await db.flush()
    return _redirect_with(
        req.redirect_uri, {"code": raw_code, "state": req.state, "iss": issuer}
    )


# ─── Token endpoint ───────────────────────────────────────────────────────────


async def _load_user(db: AsyncSession, user_id: uuid.UUID) -> User | None:
    return (
        await db.execute(
            select(User).where(User.id == user_id).options(joinedload(User.role))
        )
    ).scalar_one_or_none()


async def exchange_code(
    db: AsyncSession,
    *,
    client_id: str | None,
    code: str | None,
    redirect_uri: str | None,
    code_verifier: str | None,
    resource: str | None,
    resource_url: str,
) -> TokenPair:
    client = await _get_client(db, client_id)
    if client is None:
        raise OAuthError("invalid_client", "Unknown client", status_code=401)
    if not code or not code_verifier:
        raise OAuthError("invalid_request", "code and code_verifier are required")
    if not _VERIFIER.fullmatch(code_verifier):
        raise OAuthError("invalid_grant", "The PKCE code verifier is malformed")

    row = (
        await db.execute(
            select(McpAuthorizationCode)
            .where(McpAuthorizationCode.code_hash == hash_token(code))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if row is None or row.client_pk != client.id:
        raise OAuthError("invalid_grant", "The authorization code is not valid")
    now = utcnow()
    if row.used_at is not None:
        # Replay of a spent code: whatever it produced is suspect (§4.1.2). Only
        # while the code could still have been live — a spent code found later
        # in a log or a history file is not a switch anyone can flip to end the
        # connection. The revocation rides the request session, which commits:
        # the router returns the error rather than raising through `get_db`.
        if row.grant_id is not None and now < row.expires_at:
            await db.execute(
                update(McpGrant)
                .where(McpGrant.id == row.grant_id, McpGrant.revoked_at.is_(None))
                .values(revoked_at=now)
            )
            logger.warning(
                "MCP authorization code replayed; connection %s revoked", row.grant_id
            )
        raise OAuthError("invalid_grant", "The authorization code has been used")
    if row.expires_at < now:
        raise OAuthError("invalid_grant", "The authorization code has expired")
    if redirect_uri != row.redirect_uri:
        raise OAuthError("invalid_grant", "redirect_uri does not match the request")
    if not secrets.compare_digest(_s256(code_verifier), row.code_challenge):
        raise OAuthError("invalid_grant", "PKCE verification failed")
    bound = row.resource or resource_url
    if resource and not _same_resource(resource, bound):
        raise OAuthError("invalid_target", "resource does not match the request")

    user = await _load_user(db, row.user_id)
    if user is None or not user_may_connect(user):
        raise OAuthError("invalid_grant", "This account may no longer connect Claude")
    changed = user.password_changed_at
    if changed is not None and row.created_at < changed:
        # The password changed between "Allow" and the exchange — the person
        # may be undoing a consent they regret. The grant made now would
        # postdate the change and escape `_grant_outlived_password`.
        raise OAuthError("invalid_grant", "The authorization code is not valid")

    row.used_at = now
    grant = McpGrant(
        id=uuid.uuid4(),
        user_id=user.id,
        client_pk=client.id,
        scope=row.scope,
        resource=bound,
        created_at=now,
    )
    pair = _mint_pair(grant, now)
    db.add(grant)
    await db.flush()
    row.grant_id = grant.id
    await _purge_ended_grants(db, now)
    await db.flush()
    logger.info("MCP connection %s made for user %s", grant.id, user.id)
    return pair


async def _purge_ended_grants(db: AsyncSession, now: datetime) -> None:
    """Opportunistic cleanup: connections that ended a while ago, and spent
    codes. Nothing reads them once the console stops listing them."""
    cutoff = now - ENDED_GRANT_RETENTION
    await db.execute(
        delete(McpGrant).where(
            (McpGrant.revoked_at < cutoff) | (McpGrant.refresh_expires_at < cutoff)
        )
    )
    await db.execute(
        delete(McpAuthorizationCode).where(
            McpAuthorizationCode.expires_at < now - timedelta(days=1)
        )
    )


async def refresh(
    db: AsyncSession, *, client_id: str | None, refresh_token: str | None
) -> TokenPair:
    client = await _get_client(db, client_id)
    if client is None:
        raise OAuthError("invalid_client", "Unknown client", status_code=401)
    if not refresh_token:
        raise OAuthError("invalid_request", "refresh_token is required")
    presented = hash_token(refresh_token)
    now = utcnow()

    grant = (
        await db.execute(
            select(McpGrant)
            .where(McpGrant.refresh_token_hash == presented)
            .with_for_update()
        )
    ).scalar_one_or_none()
    if grant is None:
        await _on_spent_refresh_token(db, presented, now)
        raise OAuthError("invalid_grant", "The refresh token is not valid")

    if grant.client_pk != client.id:
        raise OAuthError("invalid_grant", "The refresh token is not valid")
    if grant.revoked_at is not None or grant.refresh_expires_at < now:
        raise OAuthError("invalid_grant", "The connection has ended — connect again")
    user = await _load_user(db, grant.user_id)
    if not _grant_still_good(grant, user):
        # Ended for good: a later change that would qualify the user again
        # must not bring this connection back.
        grant.revoked_at = now
        await db.flush()
        raise OAuthError("invalid_grant", "The connection has ended — connect again")

    # Every spent token is remembered for the token's own lifetime, so a stolen
    # one presented after any number of rotations still ends the connection.
    db.add(McpSpentRefreshToken(token_hash=presented, grant_id=grant.id, spent_at=now))
    await db.execute(
        delete(McpSpentRefreshToken).where(
            McpSpentRefreshToken.grant_id == grant.id,
            McpSpentRefreshToken.spent_at < now - REFRESH_TOKEN_TTL,
        )
    )
    pair = _mint_pair(grant, now)
    await db.flush()
    return pair


async def _on_spent_refresh_token(
    db: AsyncSession, presented: str, now: datetime
) -> None:
    """A refresh token that is not current: unknown, or spent. A spent one
    presented after the grace window is a copy in someone else's hands, so the
    connection it belongs to ends (RFC 9700 §4.14.2)."""
    spent = (
        await db.execute(
            select(McpSpentRefreshToken).where(
                McpSpentRefreshToken.token_hash == presented
            )
        )
    ).scalar_one_or_none()
    if spent is None or now - spent.spent_at < REFRESH_REUSE_GRACE:
        return
    result = await db.execute(
        update(McpGrant)
        .where(McpGrant.id == spent.grant_id, McpGrant.revoked_at.is_(None))
        .values(revoked_at=now)
    )
    if result.rowcount:
        logger.warning(
            "MCP refresh token reused; connection %s revoked", spent.grant_id
        )


async def revoke_token(db: AsyncSession, *, token: str | None) -> None:
    """RFC 7009: revoke the connection either token belongs to. Answers the
    same whether or not the token was known."""
    if not token:
        return
    digest = hash_token(token)
    await db.execute(
        update(McpGrant)
        .where(
            (McpGrant.access_token_hash == digest)
            | (McpGrant.refresh_token_hash == digest),
            McpGrant.revoked_at.is_(None),
        )
        .values(revoked_at=utcnow())
    )


# ─── Connections (the console's list) ─────────────────────────────────────────


async def list_connections(
    db: AsyncSession, user: User
) -> list[tuple[McpGrant, McpClient]]:
    now = utcnow()
    rows = await db.execute(
        select(McpGrant, McpClient)
        .join(McpClient, McpClient.id == McpGrant.client_pk)
        .where(
            McpGrant.user_id == user.id,
            McpGrant.revoked_at.is_(None),
            McpGrant.refresh_expires_at > now,
        )
        .order_by(McpGrant.created_at.desc())
    )
    return [(grant, client) for grant, client in rows.all()]


async def revoke_connection(
    db: AsyncSession, user: User, grant_id: uuid.UUID
) -> McpGrant | None:
    grant = await db.get(McpGrant, grant_id)
    if grant is None or grant.user_id != user.id or grant.revoked_at is not None:
        return None
    grant.revoked_at = utcnow()
    await db.flush()
    return grant


# ─── Resource server: who is this request? ────────────────────────────────────


async def resolve_access_token(token: str | None) -> Principal | None:
    """The user an MCP bearer token acts for, or None if it acts for nobody.

    On a session of its own, closed before the tool call runs: the tool call is
    an HTTP request into the app that checks out its own connection, and the
    MCP request has no reason to hold a second one for its whole duration.
    """
    if not token:
        return None
    now = utcnow()
    async with AsyncSessionFactory() as session:
        row = (
            await session.execute(
                select(McpGrant, McpClient.client_name)
                .join(McpClient, McpClient.id == McpGrant.client_pk)
                .where(McpGrant.access_token_hash == hash_token(token))
            )
        ).one_or_none()
        if row is None:
            return None
        grant, client_name = row
        if grant.revoked_at is not None or grant.access_expires_at < now:
            return None
        user = await _load_user(session, grant.user_id)
        if not _grant_still_good(grant, user):
            # Ended, not paused (see `end_grants_not_permitted`), on this side
            # session for the same reason as the stamp below.
            try:
                await session.execute(
                    update(McpGrant)
                    .where(McpGrant.id == grant.id, McpGrant.revoked_at.is_(None))
                    .values(revoked_at=now)
                )
                await session.commit()
            except Exception:  # pragma: no cover - best effort
                logger.exception("Could not end MCP connection %s", grant.id)
                await session.rollback()
            return None
        if grant.last_used_at is None or now - grant.last_used_at >= LAST_USED_REFRESH:
            # Bookkeeping on this side session, committed on its own: it must
            # survive a tool call that fails, and it is worth nothing that
            # should ever fail one (CLAUDE.md rule 2).
            try:
                await session.execute(
                    update(McpGrant)
                    .where(McpGrant.id == grant.id)
                    .values(last_used_at=now)
                )
                await session.commit()
                grant.last_used_at = now
            except Exception:  # pragma: no cover - best effort
                logger.exception("Could not stamp MCP connection %s", grant.id)
                await session.rollback()
        return Principal(user=user, grant=grant, client_name=client_name)
