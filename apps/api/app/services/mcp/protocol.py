"""
The MCP JSON-RPC surface: initialize, ping, tools/list, tools/call.

Streamable HTTP in its stateless form: every POST carries one JSON-RPC message
and gets one JSON response (or 202 for a notification). There is no session to
keep and nothing server-initiated to stream, so nothing here survives a
request — which is also what lets it run in the ordinary API worker.

Five tools, because ~800 operations do not fit in a tool list. The model finds
what it needs (`search_operations`), reads its contract (`describe_operation`),
then calls it (`api_get` / `api_mutate`). Reads and writes are separate tools
so a client can let reads run unattended and ask a person before a write; the
annotations say which is which, and a read-only connection refuses
`api_mutate` outright.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass
from typing import Any

from fastapi import Request

from app.services.mcp import dispatch
from app.services.mcp.catalogue import SURFACES, Catalogue, Operation
from app.services.mcp.oauth_service import Principal

__all__ = ["PROTOCOL_VERSIONS", "ToolContext", "handle_message"]

logger = logging.getLogger("mm.mcp")

#: Newest first. An `initialize` naming one of these gets it back; anything
#: else gets the newest, and the client decides whether it can speak it.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26")

SERVER_INFO = {
    "name": "melting-moments",
    "title": "Melting Moments",
    "version": "1.0.0",
}

INSTRUCTIONS = """\
You are connected to Melting Moments Cakes (a UAE bakery) as the signed-in \
staff member shown by `whoami`. Everything you do runs through the same API, \
permission checks and audit trail as that person using the admin console \
(surface "admin") or the cash register (surface "pos"). You can do exactly \
what their role allows — no more.

How to work:
1. `search_operations` with a few words ("refund order", "stock level") to \
find the operation. Call it with no query to see the areas.
2. `describe_operation` for its parameters, request body and response shape.
3. `api_get` for reads; `api_mutate` for changes. Confirm changes with the \
person first unless they have clearly asked for that exact change.

Money (prices, totals, VAT, discounts, refunds) is always computed by the \
server: read it from responses, never calculate it yourself. Amounts are AED. \
List endpoints page; pass the paging parameters `describe_operation` shows \
rather than asking for everything at once. Order status changes go through the \
order's own transition operations.\
"""

_SURFACE_SCHEMA = {
    "type": "string",
    "enum": list(SURFACES),
    "description": (
        "'admin' = the admin console's API (orders, catalogue, inventory, "
        "staff, reports, settings…); 'pos' = the cash register's API (checks, "
        "tills, kitchen, POS reports…)."
    ),
}
_PATH_SCHEMA = {
    "type": "string",
    "description": (
        "The path without /api/v1, with parameters filled in, e.g. "
        "/orders/MM-10234 or /inventory/levels."
    ),
}
_QUERY_SCHEMA = {
    "type": "object",
    "description": "Query-string parameters, as describe_operation lists them.",
    "additionalProperties": True,
}

TOOLS: list[dict[str, Any]] = [
    {
        "name": "whoami",
        "title": "Who am I connected as",
        "description": (
            "The staff member this connection acts as: role, permissions, and "
            "whether the connection may make changes."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "search_operations",
        "title": "Find an API operation",
        "description": (
            "Search the admin and register operations this person can use, by "
            "keywords matched against the path, summary and area. With no query "
            "and no tag, lists the areas instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Keywords, e.g. 'purchase order receive'.",
                },
                "surface": _SURFACE_SCHEMA,
                "tag": {
                    "type": "string",
                    "description": "Restrict to one area, e.g. 'Orders'.",
                },
                "access": {
                    "type": "string",
                    "enum": ["read", "write"],
                    "description": "Only reads (GET) or only changes.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 100,
                    "default": 30,
                },
            },
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "describe_operation",
        "title": "Describe an API operation",
        "description": (
            "Parameters, request body schema, response schema and required "
            "permission for one operation. `path` may be the template "
            "(/orders/{order_id}) or a concrete path. To expand a nested schema "
            "the description cut short, pass `schema` with its name instead."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "surface": _SURFACE_SCHEMA,
                "method": {
                    "type": "string",
                    "enum": ["GET", "POST", "PUT", "PATCH", "DELETE"],
                },
                "path": _PATH_SCHEMA,
                "schema": {
                    "type": "string",
                    "description": "A schema name from an earlier description.",
                },
            },
            "required": ["surface"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "api_get",
        "title": "Read from Melting Moments",
        "description": "Run a read (GET) operation as this staff member and return the response.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "surface": _SURFACE_SCHEMA,
                "path": _PATH_SCHEMA,
                "query": _QUERY_SCHEMA,
            },
            "required": ["surface", "path"],
        },
        "annotations": {
            "readOnlyHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
    },
    {
        "name": "api_mutate",
        "title": "Make a change in Melting Moments",
        "description": (
            "Run a POST/PUT/PATCH/DELETE operation as this staff member. This "
            "changes live data — orders, stock, prices, staff — exactly as the "
            "console would, and is recorded in the audit log under their name. "
            "Send `body` as JSON, or `form` + `files` for an upload "
            "(files: {field: {filename, content_type, content_base64}}). When an "
            "operation takes an Idempotency-Key (payments do), pass "
            "`idempotency_key` and reuse the same value if you retry, so a retry "
            "can never record it twice."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "surface": _SURFACE_SCHEMA,
                "method": {
                    "type": "string",
                    "enum": ["POST", "PUT", "PATCH", "DELETE"],
                },
                "path": _PATH_SCHEMA,
                "query": _QUERY_SCHEMA,
                "body": {"description": "JSON request body."},
                "form": {"type": "object", "additionalProperties": True},
                "files": {"type": "object", "additionalProperties": True},
                "idempotency_key": {
                    "type": "string",
                    "description": "Sent as the Idempotency-Key header.",
                },
            },
            "required": ["surface", "method", "path"],
        },
        "annotations": {
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": False,
            "openWorldHint": False,
        },
    },
]
_TOOL_NAMES = {tool["name"] for tool in TOOLS}


@dataclass
class ToolContext:
    principal: Principal
    catalogue: Catalogue
    origin: Request


class ToolError(Exception):
    """A tool call that failed in a way the model should read and fix."""


# ─── JSON-RPC ─────────────────────────────────────────────────────────────────


def _error(msg_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


def _result(msg_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


async def handle_message(message: Any, ctx: ToolContext) -> dict[str, Any] | None:
    """One JSON-RPC message in, its response out (None for a notification or a
    response from the client, which want no answer)."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid JSON-RPC message")
    method = message.get("method")
    msg_id = message.get("id")
    if method is None and ("result" in message or "error" in message):
        return None  # the client answering a request (this server sends none)
    if method is None:
        return _error(msg_id, -32600, "A request needs a method")
    if "id" not in message:
        return None  # a notification
    if not isinstance(method, str):
        return _error(msg_id, -32600, "method must be a string")
    params = message.get("params") or {}
    if not isinstance(params, dict):
        return _error(msg_id, -32602, "params must be an object")

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        return _result(
            msg_id,
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": SERVER_INFO,
                "instructions": INSTRUCTIONS,
            },
        )
    if method == "ping":
        return _result(msg_id, {})
    if method == "tools/list":
        return _result(msg_id, {"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        if not isinstance(name, str) or name not in _TOOL_NAMES:
            return _error(msg_id, -32602, f"Unknown tool: {name}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _error(msg_id, -32602, "arguments must be an object")
        return _result(msg_id, await _call_tool(name, arguments, ctx))
    return _error(msg_id, -32601, f"Method not found: {method}")


async def _call_tool(
    name: str, args: dict[str, Any], ctx: ToolContext
) -> dict[str, Any]:
    try:
        payload, is_error = await _TOOL_IMPLS[name](args, ctx)
    except (ToolError, dispatch.DispatchError) as exc:
        payload, is_error = {"error": str(exc)}, True
    except Exception:
        logger.exception("MCP tool %s failed", name)
        payload, is_error = (
            {"error": "The tool failed unexpectedly; it has been logged."},
            True,
        )
    text = (
        payload
        if isinstance(payload, str)
        else json.dumps(payload, ensure_ascii=False, default=str)
    )
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


# ─── Tools ────────────────────────────────────────────────────────────────────


def _surface(args: dict[str, Any], *, required: bool = True) -> str | None:
    surface = args.get("surface")
    if surface is None and not required:
        return None
    if surface not in SURFACES:
        raise ToolError(f"surface must be one of {list(SURFACES)}")
    return surface


def _path(args: dict[str, Any]) -> str:
    path = args.get("path")
    if not isinstance(path, str) or not path.strip():
        raise ToolError("path is required, e.g. /orders")
    return path.strip()


def _optional_str(args: dict[str, Any], key: str) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > 200:
        raise ToolError(f"{key} must be a short string")
    return value.strip()


def _object(args: dict[str, Any], key: str) -> dict[str, Any] | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ToolError(f"{key} must be an object")
    return value


async def _whoami(args: dict[str, Any], ctx: ToolContext) -> tuple[Any, bool]:
    user, grant = ctx.principal.user, ctx.principal.grant
    return (
        {
            "user": {
                "id": str(user.id),
                "email": user.email,
                "name": user.display_name,
                "role": user.role.name if user.role else None,
                "is_admin": user.is_admin,
                "is_superadmin": user.is_superadmin,
                "permissions": "all"
                if user.is_superadmin
                else sorted(user.permissions),
            },
            "connection": {
                "client": ctx.principal.client_name,
                "scope": grant.scope,
                "can_make_changes": grant.can_write,
                "connected_at": grant.created_at.isoformat(),
            },
            "hint": "Branches this person works at: api_get pos /staff/me/branches",
        },
        False,
    )


_WORD = re.compile(r"[a-z0-9]+")
#: Words that say nothing about which operation is meant ("how do I refund an
#: order" is a search for "refund order").
_STOP = frozenset(
    "a an and are as at be by can do does for from get how i in into is it list "
    "me my of on or show the this to want we what when where which who with you "
    "all any".split()
)
#: The shop's words for things whose API name differs.
_SYNONYMS = {
    "stock": ("inventory", "levels"),
    "inventory": ("stock",),
    "price": ("pricing", "prices", "cost"),
    "sales": ("orders", "revenue", "report"),
    "staff": ("users", "employees"),
    "employee": ("staff", "employees"),
    "refund": ("refunds", "void"),
    "cake": ("product", "products"),
    "item": ("product", "products"),
    "supplier": ("suppliers", "purchase"),
    "till": ("tills", "drawer"),
    "check": ("orders", "pos"),
    "discount": ("promotions", "promo", "coupon"),
    "delivery": ("zones", "courier", "drivers"),
}


def _terms(query: str) -> list[tuple[str, ...]]:
    """Each meaningful query word, with the words that may stand in for it."""
    words = [w for w in _WORD.findall(query) if w not in _STOP] or _WORD.findall(query)
    out = []
    for word in words:
        forms = {word, *_SYNONYMS.get(word, ())}
        if len(word) > 3 and word.endswith("s"):
            forms.add(word[:-1])  # "orders" finds "order"
        out.append(tuple(forms))
    return out


def _haystack(op: Operation, spec: dict[str, Any]) -> dict[str, str]:
    params = " ".join(str(p.get("name", "")) for p in spec.get("parameters", []))
    return {
        "path": op.path.lower().replace("-", " ").replace("_", " "),
        "summary": op.summary.lower(),
        "tag": op.tag.lower(),
        "description": str(spec.get("description") or "")[:400].lower(),
        "params": params.lower().replace("_", " "),
    }


def _score(terms: list[tuple[str, ...]], hay: dict[str, str]) -> int:
    """Weighted hits, any term may miss; covering more of the query wins."""
    weights = {"path": 3, "summary": 3, "tag": 2, "description": 1, "params": 1}
    total = covered = 0
    for forms in terms:
        hit = max(
            sum(w for field, w in weights.items() if form in hay[field])
            for form in forms
        )
        if hit:
            covered += 1
            total += hit
    if not covered:
        return 0
    return total + 10 * covered + (25 if covered == len(terms) else 0)


def _listing(op: Operation, also_on: list[str] | None = None) -> dict[str, Any]:
    out = {
        "surface": op.surface,
        "method": op.method,
        "path": op.path,
        "summary": op.summary,
        "area": op.tag,
        "access": op.access,
    }
    if also_on:
        out["also_on"] = also_on
    return out


async def _search(args: dict[str, Any], ctx: ToolContext) -> tuple[Any, bool]:
    surface = _surface(args, required=False)
    query = str(args.get("query") or "").strip().lower()
    tag = str(args.get("tag") or "").strip().lower()
    access = args.get("access")
    if access not in (None, "read", "write"):
        raise ToolError("access must be 'read' or 'write'")
    try:
        limit = max(1, min(int(args.get("limit") or 30), 100))
    except (TypeError, ValueError):
        raise ToolError("limit must be a number")

    user = ctx.principal.user
    usable = [
        op
        for op in ctx.catalogue.exposed(surface)
        if op.permits(user) and (access is None or op.access == access)
    ]

    if not query and not tag:
        areas: dict[tuple[str, str], int] = {}
        for op in usable:
            areas[(op.surface, op.tag)] = areas.get((op.surface, op.tag), 0) + 1
        return (
            {
                "areas": [
                    {"surface": s, "area": t, "operations": n}
                    for (s, t), n in sorted(areas.items())
                ],
                "hint": "Search with keywords, or pass tag=<area> to list one area.",
            },
            False,
        )

    terms = _terms(query)
    ranked: list[tuple[int, Operation]] = []
    for op in usable:
        if tag and op.tag.lower() != tag:
            continue
        if terms:
            spec = ctx.catalogue.openapi_operation(op)
            score = _score(terms, _haystack(op, spec))
            if score == 0:
                continue
        else:
            score = 1
        ranked.append((score, op))
    ranked.sort(
        key=lambda pair: (-pair[0], pair[1].surface, pair[1].path, pair[1].method)
    )
    # Most register operations are mounted on the admin API too: list each once,
    # naming the other surface, rather than every result twice.
    merged: dict[tuple[str, str], tuple[Operation, list[str]]] = {}
    for _, op in ranked:
        key = (op.method, op.path)
        if key in merged:
            merged[key][1].append(op.surface)
        else:
            merged[key] = (op, [])
    listed = list(merged.values())
    return (
        {
            "count": len(listed),
            "operations": [_listing(op, also) for op, also in listed[:limit]],
            **(
                {
                    "note": f"Showing {limit} of {len(listed)}; narrow the query or raise limit."
                }
                if len(listed) > limit
                else {}
            ),
        },
        False,
    )


def _deref(
    node: Any,
    components: dict[str, Any],
    depth: int,
    seen: tuple[str, ...],
    *,
    names: bool = False,
) -> Any:
    """Inline `$ref`s, stopping at cycles and at *depth* so a deep model does
    not explode the tool result. *names* marks a `properties` mapping, whose
    keys are field names — a field called `examples` is kept."""
    if isinstance(node, list):
        return [_deref(n, components, depth, seen) for n in node]
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str) and ref.startswith("#/components/schemas/"):
        name = ref.rsplit("/", 1)[-1]
        if name in seen or depth <= 0:
            return {
                "$ref": name,
                "note": (
                    "nested schema; call describe_operation with "
                    f'schema="{name}" to expand it'
                ),
            }
        target = components.get(name, {})
        return {"title": name, **_deref(target, components, depth - 1, seen + (name,))}
    return {
        key: _deref(value, components, depth, seen, names=(key == "properties"))
        for key, value in node.items()
        if names or key not in ("examples", "example")
    }


def _describe_schema(schema: Any, components: dict[str, Any]) -> Any:
    for depth in (6, 4, 2, 1):
        out = _deref(schema, components, depth, ())
        if len(json.dumps(out, default=str)) <= 30_000:
            return out
    return out


async def _describe(args: dict[str, Any], ctx: ToolContext) -> tuple[Any, bool]:
    surface = _surface(args)
    schema_name = args.get("schema")
    if schema_name is not None:
        components = (
            ctx.catalogue.openapi(surface).get("components", {}).get("schemas", {})
        )
        if not isinstance(schema_name, str) or schema_name not in components:
            raise ToolError(f"No schema named {schema_name!r} on {surface}")
        return (
            {
                "schema": schema_name,
                "definition": _describe_schema(
                    {"$ref": f"#/components/schemas/{schema_name}"}, components
                ),
            },
            False,
        )
    method = str(args.get("method") or "").upper()
    path = _path(args).partition("?")[0]
    if "{" not in path:
        # A concrete path is matched the way a call would route it.
        path = dispatch.canonical_path(path)
    op, allowed = ctx.catalogue.resolve(surface, method, path)
    if op is None:
        if allowed:
            raise ToolError(f"That path answers to {', '.join(allowed)}, not {method}")
        raise ToolError("No such operation. Use search_operations to find one.")
    if not op.exposed:
        raise ToolError(f"{op.key} is not available over MCP: {op.reason}")

    spec = ctx.catalogue.openapi_operation(op)
    components = (
        ctx.catalogue.openapi(op.surface).get("components", {}).get("schemas", {})
    )
    params = [
        {
            "name": p.get("name"),
            "in": p.get("in"),
            "required": p.get("required", False),
            "description": p.get("description"),
            "schema": _describe_schema(p.get("schema"), components),
        }
        for p in spec.get("parameters", [])
        if p.get("in") in ("path", "query")
        or (p.get("in") == "header" and p.get("name", "").lower() == "idempotency-key")
    ]
    body = None
    content = (spec.get("requestBody") or {}).get("content") or {}
    if content:
        ctype, media = next(iter(content.items()))
        body = {
            "content_type": ctype,
            "required": (spec.get("requestBody") or {}).get("required", False),
            "schema": _describe_schema(media.get("schema"), components),
            "send_as": "body" if "json" in ctype else "form + files",
        }
    response = None
    for code in ("200", "201", "202"):
        media = ((spec.get("responses") or {}).get(code) or {}).get("content") or {}
        if media:
            ctype, item = next(iter(media.items()))
            response = {
                "status": int(code),
                "content_type": ctype,
                "schema": _describe_schema(item.get("schema"), components),
            }
            break

    user = ctx.principal.user
    return (
        {
            "surface": op.surface,
            "method": op.method,
            "path": op.path,
            "summary": op.summary,
            "description": spec.get("description"),
            "access": op.access,
            "tool": "api_get" if op.access == "read" else "api_mutate",
            "requires": list(op.requirements) or None,
            "you_may_call_it": op.permits(user),
            "parameters": params,
            "request_body": body,
            "response": response,
        },
        False,
    )


def _render_result(op: Operation, result: dispatch.CallResult) -> tuple[Any, bool]:
    payload: dict[str, Any] = {"status": result.status, "body": result.body}
    if result.truncated:
        payload["truncated"] = True
        payload["note"] = (
            f"{result.omitted} list item(s) were left out to fit"
            if result.omitted
            else "The response text was cut to fit"
        ) + (". Use the operation's paging or filter parameters to ask for less.")
    return payload, not result.ok


async def _api_get(args: dict[str, Any], ctx: ToolContext) -> tuple[Any, bool]:
    op, result = await dispatch.call(
        ctx.catalogue,
        surface=_surface(args),
        method="GET",
        path=_path(args),
        user=ctx.principal.user,
        origin=ctx.origin,
        client_name=ctx.principal.client_name,
        query=_object(args, "query"),
    )
    return _render_result(op, result)


async def _api_mutate(args: dict[str, Any], ctx: ToolContext) -> tuple[Any, bool]:
    if not ctx.principal.grant.can_write:
        raise ToolError(
            "This connection is read-only. To make changes, reconnect and tick "
            "'Allow changes' on the Melting Moments consent screen."
        )
    method = str(args.get("method") or "").upper()
    if method not in ("POST", "PUT", "PATCH", "DELETE"):
        raise ToolError(
            "method must be POST, PUT, PATCH or DELETE (use api_get for reads)"
        )
    op, result = await dispatch.call(
        ctx.catalogue,
        surface=_surface(args),
        method=method,
        path=_path(args),
        user=ctx.principal.user,
        origin=ctx.origin,
        client_name=ctx.principal.client_name,
        query=_object(args, "query"),
        body=args.get("body"),
        form=_object(args, "form"),
        files=_object(args, "files"),
        idempotency_key=_optional_str(args, "idempotency_key"),
    )
    return _render_result(op, result)


_TOOL_IMPLS = {
    "whoami": _whoami,
    "search_operations": _search,
    "describe_operation": _describe,
    "api_get": _api_get,
    "api_mutate": _api_mutate,
}
