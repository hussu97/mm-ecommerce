"""
The MCP server reaches what the console and the register reach — and no more.

The catalogue (`app/services/mcp/catalogue.py`) is derived from both apps'
route tables, so a new staff route is exposed with no edit here. What these
tests pin is the *boundary* (CLAUDE.md rule 12):

* **The console's calls**: every API path the admin console calls resolves to
  an operation the MCP exposes, unless it is a credential route. If the console
  starts calling something the MCP refuses, Claude has lost an ability the
  console has — this fails and names it.
* **The register's routes**: every POS route is exposed unless it speaks for a
  paired device or is a sign-in.
* **Nothing new slips out silently**: the admin routes the MCP refuses as "not
  a staff operation" are pinned below. A new one is a decision — a customer
  route goes in `CUSTOMER_AND_PUBLIC`; a staff write whose permission check is
  inline goes in `catalogue.INCLUDED` with the check it makes.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.main import app as web_app
from app.services.mcp import catalogue as catalogue_module
from app.services.mcp.dispatch import catalogue_for

ADMIN_ROOT = Path(__file__).resolve().parents[3] / "admin"

#: Writes on the storefront app the MCP refuses because no staff member does
#: them from the console: a shopper's cart, checkout, addresses and enquiries,
#: payment and courier webhooks, terminal pairing and cashier sign-in.
CUSTOMER_AND_PUBLIC = {
    "POST /redirects/hit",
    "POST /cart/items",
    "PUT /cart/items/{item_id}",
    "PUT /cart/items/{item_id}/note",
    "DELETE /cart/items/{item_id}",
    "DELETE /cart",
    "PUT /cart/promo",
    "POST /cart/merge",
    "POST /delivery/calculate",
    "POST /delivery/quote",
    "POST /promo-codes/validate",
    "POST /loyalty/status",
    "POST /orders",
    "POST /orders/preview",
    "POST /orders/track",
    "POST /addresses",
    "PUT /addresses/{address_id}",
    "DELETE /addresses/{address_id}",
    "PUT /addresses/{address_id}/default",
    "POST /payments/create-session",
    "POST /payments/apple-pay/intent",
    "POST /payments/apple-pay/paymob-session",
    "POST /payments/webhooks/stripe",
    "POST /payments/webhooks/ziina",
    "POST /payments/webhooks/{gateway}",
    "POST /webhooks/stripe",
    "POST /webhooks/ziina",
    "POST /webhooks/lalamove",
    "POST /webhooks/noon-send",
    "POST /webhooks/noon-send/tracking",
    "POST /webhooks/slider",
    "POST /custom-orders/enquiry",
    "POST /custom-orders/enquiry/image",
    "POST /devices/pair",
    "POST /staff/pin-login",
}

#: Reasons an operation the console or the register calls may still be refused.
_RULE_REASONS = ("credentials:",)


@pytest.fixture(scope="module")
def catalogue():
    return catalogue_for(web_app)


_LITERAL = re.compile(r"""[`'"](/[a-z][^`'"\s…]*)""")
#: `api.post<T>(` / `x.delete(` right before the literal names the method.
_VERB_BEFORE = re.compile(r"\.(get|post|put|patch|delete)\s*(?:<[^()]*>)?\(\s*$")
#: `request<T>(` / `requestBlob(`: the method is in its options, or it is a GET.
_REQUEST_BEFORE = re.compile(r"\brequest(?:Blob)?\s*(?:<[^()]*>)?\(\s*$")
_METHOD_OPTION = re.compile(r"""method:\s*['"](GET|POST|PUT|PATCH|DELETE)['"]""")


def _admin_api_calls() -> set[tuple[str | None, str]]:
    """`(method, literal)` for every path-like literal in the console's source.

    The method comes from the call site when there is one — `api.post(...)`, or
    `request(..., {method: 'PUT'})` — and is None for a bare literal (a page
    route, an asset, a path held in a variable first). Over-inclusive on
    purpose; the caller keeps only what resolves to an API route.
    """
    found: set[tuple[str | None, str]] = set()
    for folder in ("lib", "app", "components", "hooks"):
        for file in (ADMIN_ROOT / folder).rglob("*.ts*"):
            if "node_modules" in file.parts or ".test." in file.name:
                continue
            source = file.read_text()
            for match in _LITERAL.finditer(source):
                before = source[max(0, match.start() - 80) : match.start()]
                method: str | None = None
                if verb := _VERB_BEFORE.search(before):
                    method = verb.group(1).upper()
                elif _REQUEST_BEFORE.search(before):
                    option = _METHOD_OPTION.search(
                        source, match.end(), match.end() + 300
                    )
                    method = option.group(1) if option else "GET"
                found.add((method, match.group(1)))
    return found


def _normalise(literal: str) -> str:
    """`/orders/${id}/status${qs}` → `/orders/x/status`: an interpolated path
    segment becomes a placeholder value, a trailing interpolation (a query
    string) is dropped."""
    path = re.sub(r"(?<=/)\$\{[^}]*\}", "x", literal)
    path = re.sub(r"\$\{[^}]*\}", "", path)
    path = path.split("${")[0].split("?")[0]
    return path.rstrip("/") or "/"


def test_the_console_source_is_where_this_test_looks():
    assert (ADMIN_ROOT / "lib" / "api.ts").is_file(), ADMIN_ROOT


def test_every_route_the_console_calls_is_reachable(catalogue):
    admin_ops = [op for op in catalogue.operations if op.surface == "admin"]
    resolved = with_method = 0
    unreachable: list[str] = []
    for method, literal in sorted(_admin_api_calls(), key=lambda c: (c[1], c[0] or "")):
        path = _normalise(literal)
        if method is not None:
            op, _ = catalogue.resolve("admin", method, path)
            ops = [op] if op is not None else []
        else:
            # A bare literal: method unknown, so any operation on the path.
            ops = [op for op in admin_ops if op.matches(path)]
        if not ops:
            continue  # a page route, an asset — not an API call
        resolved += 1
        with_method += method is not None
        if any(op.exposed for op in ops):
            continue
        if all((op.reason or "").startswith(_RULE_REASONS) for op in ops):
            continue
        unreachable.append(
            f"{method or '?'} {literal}: "
            + "; ".join(f"{op.method} → {op.reason}" for op in ops)
        )
    # The extractor still finds the console's calls, most with their method
    # (~365 and ~330 when this was written).
    assert resolved > 250 and with_method > 200, (resolved, with_method)
    assert not unreachable, (
        "the admin console calls these, and the MCP server refuses them — expose "
        "them (a staff gate, or catalogue.INCLUDED for an inline check):\n  "
        + "\n  ".join(unreachable)
    )


def test_every_register_route_is_reachable_unless_it_speaks_for_a_device(catalogue):
    refused = [
        op.key
        for op in catalogue.operations
        if op.surface == "pos"
        and not op.exposed
        and not (op.reason or "").startswith("device-bound")
        and f"{op.method} {op.path}"
        not in {"POST /devices/pair", "POST /staff/pin-login"}
        # Hidden on purpose, with the reason written beside it.
        and (op.surface, op.method, op.path) not in catalogue_module.EXCLUDED
    ]
    assert not refused, refused


def test_unexposed_storefront_writes_are_all_accounted_for(catalogue):
    refused = {
        f"{op.method} {op.path}"
        for op in catalogue.operations
        if op.surface == "admin"
        and not op.exposed
        and (op.reason or "").startswith("not a staff operation")
    }
    new = sorted(refused - CUSTOMER_AND_PUBLIC)
    assert not new, (
        "these storefront routes are refused by the MCP server as not staff "
        "operations. If a staff member does this from the console, its "
        "permission check is probably inline: add it to catalogue.INCLUDED with "
        "the check it makes. If it is a customer or webhook route, add it to "
        "CUSTOMER_AND_PUBLIC here:\n  " + "\n  ".join(new)
    )
    stale = sorted(CUSTOMER_AND_PUBLIC - refused)
    assert not stale, f"no longer refused (or gone) — trim CUSTOMER_AND_PUBLIC: {stale}"


def test_named_entries_name_real_routes(catalogue):
    keys = {(op.surface, op.method, op.path) for op in catalogue.operations}
    for name, table in (
        ("INCLUDED", catalogue_module.INCLUDED),
        ("EXCLUDED", catalogue_module.EXCLUDED),
    ):
        stale = sorted(set(table) - keys)
        assert not stale, f"catalogue.{name} names routes that do not exist: {stale}"


def test_no_credential_device_or_consent_route_is_exposed(catalogue):
    leaked = [
        op.key
        for op in catalogue.exposed()
        if op.path.startswith(("/auth/", "/mcp/"))
        or op.path in ("/devices/pair", "/staff/pin-login", "/devices/heartbeat")
    ]
    assert not leaked, leaked


def test_every_exposed_write_declares_who_may_do_it(catalogue):
    """A write the MCP exposes is gated in its signature, or named in INCLUDED
    with the inline check it makes, or lives on the staff-only register app."""
    ungated = [
        op.key
        for op in catalogue.exposed("admin")
        if op.access == "write"
        and not op.requirements
        and (op.surface, op.method, op.path) not in catalogue_module.INCLUDED
    ]
    assert not ungated, ungated


def test_both_surfaces_are_substantial(catalogue):
    admin = sum(1 for _ in catalogue.exposed("admin"))
    pos = sum(1 for _ in catalogue.exposed("pos"))
    assert admin > 400 and pos > 150, (admin, pos)


def test_resolve_follows_registration_order(catalogue):
    """`/promotions/usage` is registered before `/promotions/{id}` so the
    router does not swallow it; resolving must agree with the router."""
    op, _ = catalogue.resolve("admin", "GET", "/promotions/usage")
    assert op is not None and op.path == "/promotions/usage"
    op, _ = catalogue.resolve("admin", "GET", "/api/v1/orders?status=pending")
    assert op is not None and op.path == "/orders"
    missing, allowed = catalogue.resolve("admin", "PATCH", "/promotions/usage")
    assert missing is None and "GET" in allowed


#: Request fields that set a credential of *this* system.
_CREDENTIAL_FIELDS = {"password", "new_password", "pin", "new_pin"}
#: Routes whose `password` is somebody else's: storing it opens nothing here.
_FOREIGN_CREDENTIALS = {
    ("admin", "POST", "/aggregators/accounts"): (
        "a delivery marketplace's login the ingestion worker signs in with"
    ),
}


def _body_fields(spec: dict, components: dict) -> set[str]:
    content = (spec.get("requestBody") or {}).get("content") or {}
    fields: set[str] = set()
    for media in content.values():
        schema = media.get("schema") or {}
        ref = schema.get("$ref", "")
        if ref.startswith("#/components/schemas/"):
            schema = components.get(ref.rsplit("/", 1)[-1], {})
        fields |= set((schema.get("properties") or {}).keys())
    return fields


def test_exposed_routes_that_set_credentials_refuse_a_connected_app(catalogue):
    """Canon rule 12: a password or PIN is set by a person. A connection is
    revocable and expires; a credential it chose for itself would be neither.
    Any write reachable over MCP that accepts one must call
    `permissions.ensure_person` — directly, or through a helper in its module
    that does."""
    import inspect

    missing = []
    for surface, app in catalogue.apps.items():
        components = catalogue.openapi(surface).get("components", {}).get("schemas", {})
        endpoints = {
            ctx.unique_id: ctx.dependant.call
            for ctx in catalogue_module._route_contexts(app)
        }
        for op in catalogue.exposed(surface):
            if op.access != "write":
                continue
            fields = _body_fields(catalogue.openapi_operation(op), components)
            if not fields & _CREDENTIAL_FIELDS:
                continue
            if (op.surface, op.method, op.path) in _FOREIGN_CREDENTIALS:
                continue
            endpoint = endpoints[op.operation_id]
            module = inspect.getmodule(endpoint)
            guards = {"ensure_person"} | {
                name
                for name, fn in inspect.getmembers(module, inspect.isfunction)
                if fn.__module__ == module.__name__
                and "ensure_person(" in inspect.getsource(fn)
            }
            source = inspect.getsource(endpoint)
            if not any(f"{g}(" in source for g in guards):
                missing.append(
                    f"{op.key} accepts {sorted(fields & _CREDENTIAL_FIELDS)}"
                )
    assert not missing, (
        "these routes take a credential and a connected app could call them; "
        "add `ensure_person(request, ...)`:\n  " + "\n  ".join(missing)
    )
