"""
The MCP server's HTTP surface.

Four routers, because they live at four kinds of address:

* `router` — `/api/v1/mcp/…`, the admin console's side: the consent screen's
  preview and decision, and the person's list of connected apps. Ordinary
  console routes, authenticated by the console session.
* `mcp_endpoint_router` — `POST /mcp`, the MCP endpoint itself (Streamable HTTP,
  stateless JSON). Authenticated by an MCP access token, never by a cookie, so a
  browser that happens to be signed in to the console can be made to send
  nothing here that counts.
* `oauth_router` — `/oauth/{register,token,revoke}`, the authorization server.
* `wellknown_router` — the discovery documents (RFC 9728, RFC 8414) that let a
  client connect from the bare URL.

The last three are at the root, not under `/api/v1`, because MCP clients derive
the discovery URLs from the server URL and the issuer — and they are left out
of the OpenAPI document: they are not part of the console's contract.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import uuid
from typing import Annotated
from urllib.parse import unquote_plus, urlsplit

from fastapi import APIRouter, Depends, Header, Query, Request, Response, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.deps import get_current_staff_user, get_db
from app.core.exceptions import BadRequestError, NotFoundError
from app.core.limiter import limiter
from app.core.permissions import ensure
from app.models.user import User
from app.schemas.mcp import (
    McpAuthorizationDecision,
    McpAuthorizationParams,
    McpAuthorizationPreview,
    McpAuthorizationRedirect,
    McpConnectionResponse,
)
from app.services import audit_service
from app.services.mcp import oauth_service
from app.services.mcp.dispatch import catalogue_for
from app.services.mcp.oauth_service import (
    AuthorizationRequest,
    OAuthError,
    Principal,
)
from app.services.mcp.protocol import PROTOCOL_VERSIONS, ToolContext, handle_message

__all__ = [
    "get_mcp_principal",
    "mcp_endpoint_router",
    "oauth_router",
    "router",
    "wellknown_router",
]

logger = logging.getLogger("mm.mcp.http")

router = APIRouter()
mcp_endpoint_router = APIRouter(include_in_schema=False)
oauth_router = APIRouter(include_in_schema=False)
wellknown_router = APIRouter(include_in_schema=False)

SCOPES = ["read", "write"]
#: Browser origins allowed to call `/mcp` directly. Claude's connectors call
#: from their servers and send no Origin at all; a browser page on any other
#: origin is the DNS-rebinding case the MCP spec says to refuse.
_CLAUDE_ORIGINS = ("https://claude.ai", "https://claude.com")
#: JSON-RPC batches (protocol 2025-03-26 only) are capped: each message can be
#: a tool call, and one HTTP request must not fan out into unbounded work.
MAX_BATCH = 20
#: Protocol versions that removed batching.
_NO_BATCH_VERSIONS = frozenset({"2025-06-18", "2025-11-25"})


def public_origin(request: Request) -> str:
    """This API's own public origin, as the client reached it.

    From `X-Forwarded-Proto` and `Host`: nginx is the only way in and sets the
    former (`nginx/nginx.conf`), and `TrustedHostMiddleware` has already refused
    any Host not in `ALLOWED_HOSTS` — so neither is the caller's to choose,
    which is what makes them fit for an issuer and a resource identifier.
    """
    proto = (
        (request.headers.get("x-forwarded-proto") or request.url.scheme)
        .split(",")[0]
        .strip()
    )
    if proto not in ("http", "https"):
        proto = request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


def _resource_url(request: Request) -> str:
    return public_origin(request) + "/mcp"


def _request_from(params: McpAuthorizationParams) -> AuthorizationRequest:
    return AuthorizationRequest(
        **params.model_dump(include=set(AuthorizationRequest.__dataclass_fields__))
    )


# ─── Console: consent and connected apps ──────────────────────────────────────


@router.get(
    "/authorize",
    response_model=McpAuthorizationPreview,
    summary="Preview an MCP connection request (consent screen)",
)
async def preview_authorization(
    request: Request,
    params: Annotated[McpAuthorizationParams, Query()],
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_staff_user),
) -> McpAuthorizationPreview:
    try:
        client = await oauth_service.validate_authorization_request(
            db, _request_from(params), resource_url=_resource_url(request)
        )
    except OAuthError as exc:
        raise BadRequestError(exc.description)
    return McpAuthorizationPreview(
        client_name=client.client_name,
        redirect_host=urlsplit(params.redirect_uri).netloc,
        redirect_kind=oauth_service.redirect_kind(params.redirect_uri),
        write_requested=oauth_service.write_requested(params.scope),
        can_connect=oauth_service.user_may_connect(user),
        user_email=user.email,
    )


@router.post(
    "/authorize",
    response_model=McpAuthorizationRedirect,
    summary="Approve or deny an MCP connection request",
)
async def decide_authorization(
    request: Request,
    decision: McpAuthorizationDecision,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_staff_user),
) -> McpAuthorizationRedirect:
    req = _request_from(decision)
    try:
        client = await oauth_service.validate_authorization_request(
            db, req, resource_url=_resource_url(request)
        )
    except OAuthError as exc:
        raise BadRequestError(exc.description)
    issuer = public_origin(request)
    if not decision.approve:
        return McpAuthorizationRedirect(
            redirect_to=oauth_service.deny_redirect(req, issuer=issuer)
        )

    # Inline because the body decides it: anyone on the staff may say no to a
    # connection request, only a holder of `mcp.connect` may say yes.
    ensure(user, oauth_service.CONNECT_PERMISSION)
    try:
        redirect_to = await oauth_service.approve(
            db,
            user=user,
            client=client,
            req=req,
            # Write is granted only where the client asked for it.
            allow_write=decision.allow_write
            and oauth_service.write_requested(req.scope),
            issuer=issuer,
            resource_url=_resource_url(request),
        )
    except OAuthError as exc:
        raise BadRequestError(exc.description)
    await audit_service.log_action(
        db,
        action="CREATE",
        entity_type="mcp_connection",
        entity_id=client.client_id,
        entity_label=f"Connected {client.client_name} (MCP)",
        admin=user,
        changes={
            "client_name": client.client_name,
            "redirect_uri": req.redirect_uri,
            "scope": "read write"
            if decision.allow_write and oauth_service.write_requested(req.scope)
            else "read",
        },
        request=request,
    )
    return McpAuthorizationRedirect(redirect_to=redirect_to)


@router.get(
    "/connections",
    response_model=list[McpConnectionResponse],
    summary="List my connected MCP apps",
)
async def list_connections(
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_staff_user),
) -> list[McpConnectionResponse]:
    rows = await oauth_service.list_connections(db, user)
    return [
        McpConnectionResponse(
            id=grant.id,
            client_name=client.client_name,
            redirect_host=", ".join(
                sorted({urlsplit(u).netloc for u in client.redirect_uris})
            ),
            scope=grant.scope,
            created_at=grant.created_at,
            last_used_at=grant.last_used_at,
        )
        for grant, client in rows
    ]


@router.delete(
    "/connections/{connection_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disconnect one of my MCP apps",
)
async def revoke_connection(
    connection_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(get_current_staff_user),
) -> None:
    grant = await oauth_service.revoke_connection(db, user, connection_id)
    if grant is None:
        raise NotFoundError("Connection not found")
    await audit_service.log_action(
        db,
        action="DELETE",
        entity_type="mcp_connection",
        entity_id=str(grant.id),
        entity_label="Disconnected an MCP app",
        admin=user,
        request=request,
    )


# ─── Discovery ────────────────────────────────────────────────────────────────


def _protected_resource(request: Request) -> dict[str, object]:
    origin = public_origin(request)
    return {
        "resource": origin + "/mcp",
        "authorization_servers": [origin],
        "scopes_supported": SCOPES,
        "bearer_methods_supported": ["header"],
        "resource_name": "Melting Moments",
    }


@wellknown_router.get("/.well-known/oauth-protected-resource")
async def protected_resource_metadata(request: Request) -> JSONResponse:
    return JSONResponse(_protected_resource(request))


@wellknown_router.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource_metadata_for_mcp(request: Request) -> JSONResponse:
    return JSONResponse(_protected_resource(request))


@wellknown_router.get("/.well-known/oauth-authorization-server")
async def authorization_server_metadata(request: Request) -> JSONResponse:
    origin = public_origin(request)
    return JSONResponse(
        {
            "issuer": origin,
            # The admin console's consent page: signing in there is whatever the
            # console already does, so there is no second login to secure.
            "authorization_endpoint": settings.ADMIN_URL.rstrip("/") + "/mcp/authorize",
            "token_endpoint": origin + "/oauth/token",
            "registration_endpoint": origin + "/oauth/register",
            "revocation_endpoint": origin + "/oauth/revoke",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": SCOPES,
            # RFC 9207: the authorization response names this issuer.
            "authorization_response_iss_parameter_supported": True,
        }
    )


# ─── Authorization server ─────────────────────────────────────────────────────


def _oauth_error(exc: OAuthError) -> JSONResponse:
    return JSONResponse(
        exc.as_body(),
        status_code=exc.status_code,
        headers={"Cache-Control": "no-store"},
    )


@oauth_router.post("/register", status_code=status.HTTP_201_CREATED)
@limiter.limit("20/minute")
async def register_client(
    request: Request, db: AsyncSession = Depends(get_db)
) -> JSONResponse:
    """RFC 7591 dynamic client registration. Open by design: registering grants
    nothing, and the consent screen shows the redirect host it recorded."""
    try:
        meta = json.loads(await request.body() or b"{}")
    except ValueError:
        return _oauth_error(OAuthError("invalid_client_metadata", "Body must be JSON"))
    if not isinstance(meta, dict):
        return _oauth_error(
            OAuthError("invalid_client_metadata", "Body must be an object")
        )
    # Only public clients: a client asking for another auth method is given
    # `none` in the reply (RFC 7591 §3.2.1 lets the server substitute) rather
    # than refused, since every MCP client does PKCE either way.
    try:
        client = await oauth_service.register_client(
            db,
            client_name=meta.get("client_name")
            if isinstance(meta.get("client_name"), str)
            else None,
            redirect_uris=meta.get("redirect_uris"),
        )
    except OAuthError as exc:
        return _oauth_error(exc)
    return JSONResponse(
        {
            "client_id": client.client_id,
            "client_id_issued_at": int(client.created_at.timestamp()),
            "client_name": client.client_name,
            "redirect_uris": client.redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": " ".join(SCOPES),
        },
        status_code=status.HTTP_201_CREATED,
        headers={"Cache-Control": "no-store"},
    )


def client_id_from_basic(authorization: str | None) -> str | None:
    """The client id from an HTTP Basic `Authorization` header (RFC 6749 §2.3.1).

    Some clients authenticate to the token endpoint this way even when they were
    registered public (`token_endpoint_auth_method: none`), sending the id with
    an empty secret. Reading it only from the body answered them "Unknown
    client" before the code was even looked at — how Muse's exchange failed on
    2026-12-15 after the user had approved it. The id alone proves nothing, so
    accepting it here grants nothing: PKCE still binds the code to the client.
    """
    if not authorization:
        return None
    scheme, _, encoded = authorization.partition(" ")
    if scheme.lower() != "basic" or not encoded.strip():
        return None
    try:
        decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return None
    client_id = unquote_plus(decoded.partition(":")[0])
    return client_id or None


def token_params_from_json(raw: bytes) -> dict[str, str]:
    """Token parameters sent as a JSON object rather than a form.

    RFC 6749 asks for `application/x-www-form-urlencoded`, but clients in the
    wild post JSON; read as a form, every field came back empty and the request
    failed as "Unknown client" with no hint why. Only string values count.
    """
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        return {}
    if not isinstance(body, dict):
        return {}
    return {k: v for k, v in body.items() if isinstance(k, str) and isinstance(v, str)}


@oauth_router.post("/token")
@limiter.limit("60/minute")
async def token(request: Request, db: AsyncSession = Depends(get_db)) -> JSONResponse:
    """The token endpoint. Errors are *returned*, not raised: a replayed code or
    refresh token revokes the connection it produced, and that revocation has
    to commit with the request (`get_db` rolls back on a raise)."""
    content_type = request.headers.get("content-type", "")
    if content_type.split(";")[0].strip().lower() == "application/json":
        params: dict[str, str] = token_params_from_json(await request.body())
    else:
        form = await request.form()
        params = {k: v for k, v in form.items() if isinstance(v, str)}
    basic_client_id = client_id_from_basic(request.headers.get("authorization"))
    if not params.get("client_id") and basic_client_id:
        params["client_id"] = basic_client_id

    def field(name: str) -> str | None:
        value = params.get(name)
        return value if value else None

    grant_type = field("grant_type")
    try:
        if grant_type == "authorization_code":
            pair = await oauth_service.exchange_code(
                db,
                client_id=field("client_id"),
                code=field("code"),
                redirect_uri=field("redirect_uri"),
                code_verifier=field("code_verifier"),
                resource=field("resource"),
                resource_url=_resource_url(request),
            )
        elif grant_type == "refresh_token":
            pair = await oauth_service.refresh(
                db, client_id=field("client_id"), refresh_token=field("refresh_token")
            )
        else:
            raise OAuthError(
                "unsupported_grant_type",
                "grant_type must be authorization_code or refresh_token",
            )
    except OAuthError as exc:
        # Shape only, never values: enough to tell a client's encoding problem
        # from a bad code next time a connection fails at this step.
        logger.warning(
            "mcp token %s refused: %s (content-type=%s, basic_auth=%s, fields=%s)",
            grant_type or "-",
            exc.error,
            content_type.split(";")[0] or "-",
            basic_client_id is not None,
            sorted(params),
        )
        return _oauth_error(exc)
    return JSONResponse(pair.as_body(), headers={"Cache-Control": "no-store"})


@oauth_router.post("/revoke")
@limiter.limit("60/minute")
async def revoke(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    """RFC 7009. Always 200, whether or not the token was known."""
    form = await request.form()
    value = form.get("token")
    await oauth_service.revoke_token(
        db, token=value if isinstance(value, str) else None
    )
    return Response(status_code=status.HTTP_200_OK)


# ─── The MCP endpoint ─────────────────────────────────────────────────────────


async def get_mcp_principal(
    authorization: str | None = Header(None),
) -> Principal | None:
    """The user an MCP request acts for, from its bearer token — or None, which
    the endpoint turns into the 401 challenge that starts the OAuth flow. Only
    the `Authorization` header counts: no cookie, so no CSRF."""
    if not authorization or not authorization[:7].lower() == "bearer ":
        return None
    return await oauth_service.resolve_access_token(authorization[7:].strip())


def _challenge(request: Request, description: str) -> JSONResponse:
    """RFC 9728 §5.1: point the client at the metadata that tells it where to
    get a token. A bare 401 strands it — this header is the discovery step.

    `error="invalid_token"` only when a token was actually sent: RFC 6750 §3.1
    says a request with no credentials gets the challenge without an error
    code, and that is the normal first contact, not a failure."""
    metadata = public_origin(request) + "/.well-known/oauth-protected-resource/mcp"
    params = [f'resource_metadata="{metadata}"']
    if request.headers.get("authorization"):
        params.append('error="invalid_token"')
    params.append(f'scope="{" ".join(SCOPES)}"')
    return JSONResponse(
        {"error": "invalid_token", "error_description": description},
        status_code=status.HTTP_401_UNAUTHORIZED,
        headers={"WWW-Authenticate": "Bearer " + ", ".join(params)},
    )


def _origin_allowed(origin: str | None) -> bool:
    if not origin:
        return True
    allowed = {*_CLAUDE_ORIGINS, *(o.rstrip("/") for o in settings.CORS_ORIGINS)}
    return origin.rstrip("/") in allowed


def _connection_key(request: Request) -> str:
    """Rate-limit bucket per connection, not per address: every staff member's
    Claude arrives from the same connector egress."""
    auth = request.headers.get("authorization") or ""
    return "mcp:" + hashlib.sha256(auth.encode()).hexdigest()[:24]


def _rpc_error(code: int, message: str, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": None, "error": {"code": code, "message": message}},
        status_code=status_code,
    )


@mcp_endpoint_router.post("/mcp")
@limiter.limit("240/minute", key_func=_connection_key)
async def mcp_endpoint(
    request: Request,
    principal: Principal | None = Depends(get_mcp_principal),
) -> Response:
    if not _origin_allowed(request.headers.get("origin")):
        return JSONResponse({"error": "Origin not allowed"}, status_code=403)
    version = request.headers.get("mcp-protocol-version")
    if version is not None and version not in PROTOCOL_VERSIONS:
        # Streamable HTTP: an unsupported version header MUST get a 400.
        return _rpc_error(-32600, f"Unsupported MCP-Protocol-Version {version!r}")
    if principal is None:
        return _challenge(request, "Connect Melting Moments to continue")
    resource = principal.grant.resource
    if resource and resource.rstrip("/") != _resource_url(request).rstrip("/"):
        # Audience binding (RFC 8707): a token issued for another resource is
        # not a token for this one.
        return _challenge(request, "This token was issued for a different server")

    try:
        payload = json.loads(await request.body())
    except ValueError:
        return _rpc_error(-32700, "Parse error")
    ctx = ToolContext(
        principal=principal,
        # Built off the event loop the first time: a few seconds of schema work
        # that would otherwise stall every request this worker is serving.
        catalogue=await asyncio.to_thread(catalogue_for, request.app),
        origin=request,
    )
    if isinstance(payload, list):
        # JSON-RPC batches: removed in protocol 2025-06-18, still sent by
        # clients on 2025-03-26.
        if version in _NO_BATCH_VERSIONS:
            return _rpc_error(-32600, f"Batches are not part of protocol {version}")
        if not payload:
            return _rpc_error(-32600, "An empty batch is not a request")
        if len(payload) > MAX_BATCH:
            return _rpc_error(-32600, f"At most {MAX_BATCH} messages per batch")
        replies = [
            r for m in payload if (r := await handle_message(m, ctx)) is not None
        ]
        return JSONResponse(replies) if replies else Response(status_code=202)
    reply = await handle_message(payload, ctx)
    return JSONResponse(reply) if reply is not None else Response(status_code=202)


@mcp_endpoint_router.get("/mcp")
@mcp_endpoint_router.delete("/mcp")
async def mcp_no_stream() -> Response:
    """No server-initiated stream and no sessions to end: this server is
    stateless, which the spec allows by answering 405 here."""
    return Response(
        status_code=status.HTTP_405_METHOD_NOT_ALLOWED, headers={"Allow": "POST"}
    )
