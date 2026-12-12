"""
Which operations an MCP client may call — derived, not listed.

The MCP server exposes the admin API (the storefront app's route table) and the
register API (the POS app's), as two *surfaces*. There is no hand-maintained
list of tools to drift: the catalogue is read from the live route tables every
time the process starts, so a route added to either app is reachable through
the MCP the moment it ships, carrying its own `require(...)`.

What decides exposure is `classify`, and it is a rule, not a list:

* **Exposed**: any route behind a staff gate — `require(...)`,
  `require_any(...)`, `require_superadmin()`, `get_admin_user`,
  `get_current_staff_user` (and, on the register app, where every account is
  staff by construction, `get_current_active_user`). Plus every **GET**: a
  read changes nothing, and the console's catalogue reads are the storefront's
  open (or guest-browsable) endpoints.
* **Included by name** — `INCLUDED` below: a staff write whose gate is inline
  (`ensure(...)`, because the body decides which permission applies) behind a
  plain signed-in dependency, so the rule cannot see it. Each says which check.
* **Excluded by rule**, with the reason reported to the client:
    - `/auth/*` — credentials. A connection must not mint passkeys, change
      passwords or open sessions; it is already signed in.
    - `/mcp/*` — the MCP server's own consent and connection routes. A
      read-only connection that could approve a new connection could promote
      itself to read-write.
    - device-bound routes (`X-Device-Token`) — those speak for a paired
      terminal, which a connection is not.
    - every other write that is not staff-gated: customer self-service
      (cart, checkout, addresses), webhooks and public writes.
* **Excluded by name** — `EXCLUDED` below, each with its reason. Empty is the
  goal; an entry is the deliberate act `test_mcp_catalogue.py` exists to force.

CLAUDE.md rule 12 is the contract around this module.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI
from fastapi.routing import APIRoute

from app.api.v1.aggregators import _require_push_token
from app.api.v1.devices import (
    authenticate_device,
    get_current_device,
    get_heartbeat_device,
)
from app.core.deps import (
    get_admin_user,
    get_current_active_user,
    get_current_staff_user,
    get_current_user,
)
from app.models.user import User

__all__ = [
    "API_PREFIX",
    "EXCLUDED",
    "INCLUDED",
    "Catalogue",
    "Operation",
    "SURFACES",
    "build_catalogue",
    "classify",
]

API_PREFIX = "/api/v1"

#: The two surfaces, by the name a client passes.
SURFACES = ("admin", "pos")

_DEVICE_DEPS = {get_current_device, get_heartbeat_device, authenticate_device}
_USER_DEPS = {get_current_user, get_current_active_user}

#: Routes excluded by name: `(surface, METHOD, path-without-/api/v1) → reason`.
EXCLUDED: dict[tuple[str, str, str], str] = {
    ("admin", "POST", "/sentry-debug"): (
        "diagnostics: raises on purpose to test error reporting"
    ),
    ("admin", "POST", "/pos/counter/promote"): (
        "register app only: requires the iPad's X-App-Build header"
    ),
    ("pos", "POST", "/pos/counter/promote"): (
        "register app only: requires the iPad's X-App-Build header"
    ),
}

#: Staff writes the rule cannot see, because the permission check is inline.
#: `(surface, METHOD, path) → the check the handler makes`. On the register
#: surface these are already exposed by the staff-only-app rule.
INCLUDED: dict[tuple[str, str, str], str] = {
    ("admin", "PUT", "/products/{product_id}/availability"): (
        "pos.products.availability or catalogue.manage, checked in the handler"
    ),
    ("admin", "PUT", "/products/modifier-options/{option_id}/availability"): (
        "pos.products.availability or catalogue.manage, checked in the handler"
    ),
    ("admin", "POST", "/pos/orders/{order_id}/charges"): (
        "pos.charges.open for an open charge, checked in the handler"
    ),
}

#: Methods an operation may have. HEAD/OPTIONS are transport, not abilities.
_METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE")


@dataclass(frozen=True)
class Operation:
    surface: str
    method: str
    #: Without `/api/v1`, in the route's own template form: `/orders/{order_id}`.
    path: str
    path_regex: re.Pattern[str] = field(compare=False)
    operation_id: str
    summary: str
    tag: str
    #: What the route's dependencies demand, as `User`-checkable requirements:
    #: a permission slug, `any:a|b`, `superadmin`, `admin` or `staff`.
    requirements: tuple[str, ...]
    exposed: bool
    reason: str | None = None

    @property
    def access(self) -> str:
        return "read" if self.method == "GET" else "write"

    @property
    def key(self) -> str:
        return f"{self.surface} {self.method} {self.path}"

    def permits(self, user: User) -> bool:
        """Whether *user* passes the gates the route declares. Advisory — a
        route may also check inline (`ensure`) — so it filters the search
        results, and the route itself still has the last word."""
        return all(_satisfies(user, req) for req in self.requirements)

    def matches(self, concrete_path: str) -> bool:
        return bool(self.path_regex.match(API_PREFIX + concrete_path))


def _satisfies(user: User, requirement: str) -> bool:
    if requirement == "staff":
        return bool(user.is_staff or user.is_admin)
    if requirement == "admin":
        return bool(user.is_admin)
    if requirement == "superadmin":
        return bool(user.is_superadmin)
    if requirement.startswith("any:"):
        return any(user.can(p) for p in requirement[4:].split("|"))
    return user.can(requirement)


# ─── Walking the route table ──────────────────────────────────────────────────


def _route_contexts(app: FastAPI) -> Iterator[Any]:
    """Every API route with its full path and resolved dependant, in matching
    order. FastAPI 0.141 keeps `include_router` lazy (an `_IncludedRouter`
    wrapper); its `effective_route_contexts()` yields the flattened routes with
    the prefix applied — the same objects the router matches against."""
    for route in app.routes:
        if isinstance(route, APIRoute):
            yield route
        elif type(route).__name__ == "_IncludedRouter":
            yield from route.effective_route_contexts()


def _dependants(dependant: Any) -> Iterator[Any]:
    yield dependant
    for sub in dependant.dependencies:
        yield from _dependants(sub)


def _calls(dependant: Any) -> list[Any]:
    return [d.call for d in _dependants(dependant) if d.call is not None]


def requirements_of(dependant: Any) -> tuple[str, ...]:
    reqs: list[str] = []
    for call in _calls(dependant):
        many = getattr(call, "permissions", None)
        one = getattr(call, "permission", None)
        if many:
            reqs.append("any:" + "|".join(many))
        elif one:
            reqs.append(one)
        elif call is get_admin_user:
            reqs.append("admin")
        elif call is get_current_staff_user:
            reqs.append("staff")
    return tuple(dict.fromkeys(reqs))


def classify(
    surface: str, method: str, path: str, dependant: Any
) -> tuple[bool, str | None]:
    """`(exposed, reason-if-not)` for one route. See the module docstring."""
    named = EXCLUDED.get((surface, method, path))
    if named is not None:
        return False, named
    if path == "/auth" or path.startswith("/auth/"):
        return False, "credentials: sign-in, passkeys and passwords stay with a person"
    if path == "/mcp" or path.startswith("/mcp/"):
        return (
            False,
            "credentials: the MCP server's own consent routes — a connection "
            "cannot grant, list or revoke connections",
        )
    calls = _calls(dependant)
    if any(c in _DEVICE_DEPS for c in calls):
        return False, "device-bound: answers only to a paired register (X-Device-Token)"
    if _require_push_token in calls:
        return False, "machine-to-machine: authenticated by a push token, not a user"
    if method == "GET":
        return True, None
    if requirements_of(dependant) or (surface, method, path) in INCLUDED:
        return True, None
    if surface == "pos" and any(c in _USER_DEPS for c in calls):
        # The register app admits staff only (`get_current_active_user` refuses
        # anyone else there), so a signed-in route on it is a staff route.
        return True, None
    return (
        False,
        "not a staff operation (customer self-service, webhook or public write)",
    )


def _openapi_index(app: FastAPI) -> dict[str, dict[str, Any]]:
    """operationId → OpenAPI operation, for summaries and schemas."""
    index: dict[str, dict[str, Any]] = {}
    for item in app.openapi().get("paths", {}).values():
        for op in item.values():
            if isinstance(op, dict) and "operationId" in op:
                index[op["operationId"]] = op
    return index


def _operations(surface: str, app: FastAPI) -> Iterator[Operation]:
    seen: set[tuple[str, str]] = set()
    for ctx in _route_contexts(app):
        full = ctx.path
        if not full.startswith(API_PREFIX + "/"):
            continue  # system probes, docs
        path = full[len(API_PREFIX) :]
        for method in sorted(m for m in ctx.methods if m in _METHODS):
            if (method, path) in seen:
                continue  # shadowed: the first registration wins the match
            seen.add((method, path))
            exposed, reason = classify(surface, method, path, ctx.dependant)
            summary = ctx.summary or (ctx.name or "").replace("_", " ").capitalize()
            yield Operation(
                surface=surface,
                method=method,
                path=path,
                path_regex=ctx.path_regex,
                operation_id=ctx.unique_id,
                summary=summary,
                tag=(ctx.tags[0] if ctx.tags else ""),
                requirements=requirements_of(ctx.dependant),
                exposed=exposed,
                reason=reason,
            )


# ─── The catalogue ────────────────────────────────────────────────────────────


class Catalogue:
    """Both surfaces' operations, and their OpenAPI documents for describing
    them. Built once per process (`dispatch.surfaces`)."""

    def __init__(self, apps: dict[str, FastAPI]):
        self.apps = apps
        self.operations: list[Operation] = [
            op for surface, app in apps.items() for op in _operations(surface, app)
        ]
        self._openapi: dict[str, dict[str, Any]] = {}
        self._index: dict[str, dict[str, dict[str, Any]]] = {}

    def openapi(self, surface: str) -> dict[str, Any]:
        if surface not in self._openapi:
            self._openapi[surface] = self.apps[surface].openapi()
        return self._openapi[surface]

    def openapi_operation(self, op: Operation) -> dict[str, Any]:
        if op.surface not in self._index:
            self._index[op.surface] = _openapi_index(self.apps[op.surface])
        return self._index[op.surface].get(op.operation_id, {})

    def exposed(self, surface: str | None = None) -> Iterable[Operation]:
        return (
            op
            for op in self.operations
            if op.exposed and (surface is None or op.surface == surface)
        )

    def resolve(
        self, surface: str, method: str, path: str
    ) -> tuple[Operation | None, list[str]]:
        """The operation a concrete request would reach, the way the router
        would pick it (first match in registration order), or None and the
        methods that path does answer to.

        *path* may also be the template itself (`/orders/{order_id}`), which is
        how `describe_operation` is usually asked.
        """
        method = method.upper()
        path = "/" + path.lstrip("/")
        if path.startswith(API_PREFIX + "/"):
            path = path[len(API_PREFIX) :]
        path = path.split("?", 1)[0]
        candidates = [op for op in self.operations if op.surface == surface]
        for op in candidates:
            if op.path == path and op.method == method:
                return op, []
        for op in candidates:
            if op.method == method and op.matches(path):
                return op, []
        allowed = sorted({op.method for op in candidates if op.matches(path)})
        return None, allowed


def build_catalogue(apps: dict[str, FastAPI]) -> Catalogue:
    return Catalogue(apps)
