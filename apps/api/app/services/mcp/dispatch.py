"""
Running an operation: an in-process HTTP request to the real route, as the user.

This is what "Claude is treated as a user" means mechanically. A tool call does
not reach into a service; it sends the admin or register app exactly the
request the console or the till would send, through the whole ASGI stack —
trusted-host check, rate limiter, request envelope, dependency injection,
`require(...)`, validation, the handler, its audit row, its transaction. The
only credential on it is a five-minute access token minted for the connection's
user, so the route sees that person and nobody else, and re-reads their role
and active flag as it does on every request.

`X-Forwarded-For` carries the MCP request's real client address (its rightmost
hop, `client_ip`), so the audit trail and the rate limiter see the caller
rather than "in-process".
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from dataclasses import dataclass
from datetime import timedelta
from functools import lru_cache
from typing import Any
from urllib.parse import parse_qsl, quote, unquote

import httpx
from fastapi import FastAPI, Request

from app.core.config import settings
from app.core.request_ip import client_ip
from app.core.security import create_access_token
from app.models.user import User
from app.services.mcp.catalogue import API_PREFIX, Catalogue, Operation, build_catalogue

__all__ = ["CallResult", "DispatchError", "call", "catalogue_for"]

logger = logging.getLogger("mm.mcp.dispatch")

#: The token rides one in-process request; minutes is already generous.
_TOKEN_TTL = timedelta(minutes=5)
#: A tool result is read by a model with a context window. Past this the body is
#: cut and the caller told to page or filter.
MAX_RESULT_CHARS = 100_000
#: Per uploaded file, decoded. The console's own upload cap is in the routes;
#: this only stops a runaway argument from being decoded at all. In production
#: nginx refuses any request body over 10 MB (`client_max_body_size` in
#: nginx/conf.d/ssl.conf), and base64 inflates by a third, so ~7 MB is the most
#: a file sent through MCP can be — a larger cap here would never be reached.
MAX_UPLOAD_BYTES = 7 * 1024 * 1024


class DispatchError(Exception):
    """A call that never reached a route: unknown path, wrong method, not
    exposed, bad arguments. The message is written for the model to act on."""


@dataclass(frozen=True)
class CallResult:
    status: int
    body: Any
    truncated: bool = False

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 400


@lru_cache(maxsize=1)
def _pos_app() -> FastAPI:
    # Imported here: building the register app at import time would do it in
    # every process that imports the MCP package, including the register's own.
    from app.pos_app import create_pos_app

    return create_pos_app()


_catalogues: dict[int, Catalogue] = {}


def catalogue_for(main_app: FastAPI) -> Catalogue:
    """The catalogue for this process's storefront app, built on first use."""
    key = id(main_app)
    if key not in _catalogues:
        _catalogues[key] = build_catalogue({"admin": main_app, "pos": _pos_app()})
    return _catalogues[key]


def _host_for(surface: str, origin: Request) -> str:
    """A Host header the target app's `TrustedHostMiddleware` accepts."""
    if surface == "admin":
        # The MCP request already passed this very app's host check.
        return origin.headers.get("host") or "localhost"
    explicit = [h for h in settings.POS_ALLOWED_HOSTS if h and "*" not in h]
    return explicit[0] if explicit else "localhost"


def _decode_files(
    files: dict[str, Any] | None,
) -> list[tuple[str, tuple[str, bytes, str]]]:
    out: list[tuple[str, tuple[str, bytes, str]]] = []
    for field, spec in (files or {}).items():
        for item in spec if isinstance(spec, list) else [spec]:
            if not isinstance(item, dict) or "content_base64" not in item:
                raise DispatchError(
                    f"files.{field} must be {{filename, content_base64, content_type}}"
                )
            try:
                data = base64.b64decode(item["content_base64"], validate=True)
            except (binascii.Error, ValueError, TypeError):
                raise DispatchError(f"files.{field}: content_base64 is not base64")
            if len(data) > MAX_UPLOAD_BYTES:
                raise DispatchError(
                    f"files.{field}: larger than {MAX_UPLOAD_BYTES} bytes"
                )
            out.append(
                (
                    field,
                    (
                        str(item.get("filename") or "upload"),
                        data,
                        str(item.get("content_type") or "application/octet-stream"),
                    ),
                )
            )
    return out


#: Characters RFC 3986 allows unescaped in a path. Everything else — `%`, `?`,
#: `#`, spaces — is escaped on the way out.
_PATH_SAFE = "/:@!$&'()*+,;=-._~"


def _canonical_path(path: str) -> str:
    """The path as the target app will route it: decoded once, `/api/v1`
    dropped, refused if it is anything but plain segments.

    `resolve` must approve the same string the router then matches. Starlette
    routes on the *decoded* path and httpx folds `.`/`..` segments, so without
    this `/orders/x%2Frefund` is approved as `GET /orders/{order_number}` and
    lands on `/orders/x/refund`, and a dot segment can walk out of the route it
    was approved for entirely.
    """
    decoded = unquote(path.strip())
    # `?` and `#` here were percent-encoded (the query is split off before):
    # `resolve` would cut the path at them, and the router would not.
    if any(ord(ch) < 0x20 or ch in "\\?#" for ch in decoded):
        raise DispatchError("The path contains characters a route never has")
    decoded = "/" + decoded.lstrip("/")
    if decoded == API_PREFIX or decoded.startswith(API_PREFIX + "/"):
        decoded = decoded[len(API_PREFIX) :] or "/"
    segments = decoded.split("/")[1:]
    if any(seg in ("", ".", "..") for seg in segments) and decoded != "/":
        raise DispatchError(
            f"{path!r} is not a plain path: no empty, '.' or '..' segments, and "
            "no encoded '/'"
        )
    return decoded


def _clean_query(query: dict[str, Any] | None) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in (query or {}).items():
        if value is None:
            continue
        if isinstance(value, bool):
            clean[key] = "true" if value else "false"
        elif isinstance(value, (list, tuple)):
            clean[key] = [str(v).lower() if isinstance(v, bool) else v for v in value]
        else:
            clean[key] = value
    return clean


def _read_body(response: httpx.Response) -> tuple[Any, bool]:
    if response.status_code == 204 or not response.content:
        return None, False
    ctype = response.headers.get("content-type", "")
    if "json" in ctype:
        try:
            body: Any = response.json()
        except ValueError:
            body = response.text
    elif ctype.startswith("text/") or "csv" in ctype or "xml" in ctype:
        body = response.text
    else:
        return (
            {
                "binary": True,
                "content_type": ctype or "application/octet-stream",
                "bytes": len(response.content),
                "content_disposition": response.headers.get("content-disposition"),
                "note": "A file: open it in the admin console to download it.",
            },
            False,
        )
    rendered = body if isinstance(body, str) else json.dumps(body, default=str)
    if len(rendered) > MAX_RESULT_CHARS:
        return rendered[:MAX_RESULT_CHARS], True
    return body, False


async def call(
    catalogue: Catalogue,
    *,
    surface: str,
    method: str,
    path: str,
    user: User,
    origin: Request,
    client_name: str,
    query: dict[str, Any] | None = None,
    body: Any = None,
    form: dict[str, Any] | None = None,
    files: dict[str, Any] | None = None,
) -> tuple[Operation, CallResult]:
    """Send one request to *surface* as *user*; return the route's answer."""
    if surface not in catalogue.apps:
        raise DispatchError(f"surface must be one of {sorted(catalogue.apps)}")
    if "?" in path:
        # A query string written into the path is still a query string.
        path, _, inline = path.partition("?")
        merged: dict[str, Any] = {}
        for key, value in parse_qsl(inline, keep_blank_values=True):
            merged.setdefault(key, []).append(value)
        query = {
            **{k: v[0] if len(v) == 1 else v for k, v in merged.items()},
            **(query or {}),
        }
    path = _canonical_path(path)
    op, allowed = catalogue.resolve(surface, method, path)
    if op is None:
        if allowed:
            raise DispatchError(
                f"{method.upper()} is not allowed on {path}; it answers to "
                f"{', '.join(allowed)}"
            )
        raise DispatchError(
            f"No {surface} operation matches {path}. Use search_operations to find one."
        )
    if not op.exposed:
        raise DispatchError(f"{op.key} is not available over MCP: {op.reason}")
    if "{" in path:
        raise DispatchError(
            f"Fill in the path parameters: {path} still has a {{placeholder}}"
        )
    if body is not None and (form or files):
        raise DispatchError("Send either a JSON body, or form fields/files — not both")

    token = create_access_token(
        user_id=str(user.id),
        email=user.email,
        is_admin=user.is_admin,
        expires_delta=_TOKEN_TTL,
    )
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
        "User-Agent": f"mm-mcp ({client_name})"[:200],
    }
    caller_ip = client_ip(origin)
    if caller_ip:
        headers["X-Forwarded-For"] = caller_ip
    request_id = getattr(origin.state, "request_id", None)
    if request_id:
        headers["X-Request-ID"] = str(request_id)

    kwargs: dict[str, Any] = {"params": _clean_query(query), "headers": headers}
    if form or files:
        kwargs["data"] = {k: v for k, v in (form or {}).items() if v is not None}
        kwargs["files"] = _decode_files(files)
    elif body is not None:
        kwargs["json"] = body

    transport = httpx.ASGITransport(
        app=catalogue.apps[surface],
        client=(caller_ip or "127.0.0.1", 0),
        # An unhandled error is the route's 500, which the app's own handler
        # renders (and Sentry records); the tool reports that, not a traceback.
        raise_app_exceptions=False,
    )
    async with httpx.AsyncClient(
        transport=transport, base_url=f"http://{_host_for(surface, origin)}"
    ) as client:
        response = await client.request(
            # Re-escaped, so the target decodes it back to exactly the string
            # `resolve` matched: a `%2F` sent here arrives as `%2F`, never `/`.
            op.method,
            API_PREFIX + quote(path, safe=_PATH_SAFE),
            **kwargs,
        )
    parsed, truncated = _read_body(response)
    logger.info("MCP %s as user %s -> %s", op.key, user.id, response.status_code)
    return op, CallResult(status=response.status_code, body=parsed, truncated=truncated)
