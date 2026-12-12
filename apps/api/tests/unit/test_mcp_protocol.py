"""
The MCP server's small, pure pieces: redirect-URI rules, PKCE, and JSON-RPC.

The end-to-end flow is `tests/integration/test_mcp_flow.py`; these pin the
edges it would take dozens of round trips to reach.
"""

from __future__ import annotations

import base64
import hashlib
from types import SimpleNamespace

import pytest

from app.services.mcp import oauth_service, protocol
from app.services.mcp.oauth_service import OAuthError


@pytest.mark.parametrize(
    "uri",
    [
        "https://claude.ai/api/mcp/auth_callback",
        "http://localhost:33418/callback",
        "http://127.0.0.1:8080/cb",
        "http://[::1]:9000/cb",
    ],
)
def test_acceptable_redirect_uris(uri):
    oauth_service.validate_redirect_uri(uri)


@pytest.mark.parametrize(
    "uri",
    [
        "http://evil.example/cb",  # plain http off this machine
        "https://claude.ai/cb#frag",  # fragments are forbidden (RFC 6749 §3.1.2)
        "https://user@claude.ai/cb",  # userinfo can disguise the host
        "javascript:alert(1)",
        "myapp://callback",
        "",
    ],
)
def test_refused_redirect_uris(uri):
    with pytest.raises(OAuthError):
        oauth_service.validate_redirect_uri(uri)


def test_a_loopback_redirect_may_change_port_but_nothing_else():
    registered = "http://localhost:33418/callback"
    assert oauth_service._redirect_matches(
        registered, "http://localhost:50123/callback"
    )
    assert not oauth_service._redirect_matches(
        registered, "http://localhost:50123/other"
    )
    assert not oauth_service._redirect_matches(
        registered, "http://127.0.0.1:33418/callback"
    )
    remote = "https://claude.ai/api/mcp/auth_callback"
    assert not oauth_service._redirect_matches(
        remote, "https://claude.ai/api/mcp/other"
    )


def test_s256_matches_rfc_7636_appendix_b():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    assert (
        oauth_service._s256(verifier) == "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    )
    expected = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    assert oauth_service._s256(verifier) == expected.rstrip(b"=").decode()


def test_redirects_are_told_apart_for_the_consent_screen():
    kind = oauth_service.redirect_kind
    assert kind("https://claude.ai/api/mcp/auth_callback") == "claude"
    # A loopback listener is Claude Code — or any other program on the machine,
    # so it is not reported as Claude.
    assert kind("http://localhost:1234/cb") == "this_computer"
    assert kind("http://127.0.0.1:1234/cb") == "this_computer"
    assert kind("http://[::1]:1234/cb") == "this_computer"
    assert kind("https://claude.ai.evil.example/cb") == "other"


def test_scope_defaults_to_both_when_the_client_asks_for_nothing():
    assert oauth_service.write_requested(None)
    assert oauth_service.write_requested("read write")
    assert not oauth_service.write_requested("read")


# ─── JSON-RPC ─────────────────────────────────────────────────────────────────


def _ctx():
    return protocol.ToolContext(principal=None, catalogue=None, origin=None)  # type: ignore[arg-type]


async def test_initialize_echoes_a_supported_version_and_offers_the_newest_otherwise():
    known = await protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        },
        _ctx(),
    )
    assert known["result"]["protocolVersion"] == "2025-03-26"
    assert known["result"]["capabilities"] == {"tools": {"listChanged": False}}
    unknown = await protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "initialize",
            "params": {"protocolVersion": "1999-01-01"},
        },
        _ctx(),
    )
    assert unknown["result"]["protocolVersion"] == protocol.PROTOCOL_VERSIONS[0]


async def test_notifications_and_client_responses_get_no_reply():
    assert (
        await protocol.handle_message(
            {"jsonrpc": "2.0", "method": "notifications/initialized"}, _ctx()
        )
        is None
    )
    assert (
        await protocol.handle_message({"jsonrpc": "2.0", "id": 7, "result": {}}, _ctx())
        is None
    )


async def test_errors_use_the_json_rpc_codes():
    missing = await protocol.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/list"}, _ctx()
    )
    assert missing["error"]["code"] == -32601
    bad_tool = await protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "rm_rf"},
        },
        _ctx(),
    )
    assert bad_tool["error"]["code"] == -32602
    not_rpc = await protocol.handle_message({"id": 3, "method": "ping"}, _ctx())
    assert not_rpc["error"]["code"] == -32600


def test_reads_and_writes_are_told_apart_in_the_annotations():
    tools = {tool["name"]: tool for tool in protocol.TOOLS}
    for name in ("whoami", "search_operations", "describe_operation", "api_get"):
        assert tools[name]["annotations"]["readOnlyHint"] is True
    assert tools["api_mutate"]["annotations"]["readOnlyHint"] is False
    assert tools["api_mutate"]["annotations"]["destructiveHint"] is True


async def test_a_read_only_connection_is_refused_before_anything_is_sent():
    principal = SimpleNamespace(
        grant=SimpleNamespace(can_write=False), user=None, client_name="x"
    )
    ctx = protocol.ToolContext(principal=principal, catalogue=None, origin=None)  # type: ignore[arg-type]
    reply = await protocol.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "api_mutate",
                "arguments": {"surface": "admin", "method": "POST", "path": "/x"},
            },
        },
        ctx,
    )
    assert reply["result"]["isError"] is True
    assert "read-only" in reply["result"]["content"][0]["text"]


# ─── Dispatch: the path approved is the path routed ──────────────────────────


@pytest.mark.parametrize(
    ("given", "routed"),
    [
        ("/orders/MM-1001", "/orders/MM-1001"),
        ("orders/MM-1001", "/orders/MM-1001"),
        ("/api/v1/orders/MM-1001", "/orders/MM-1001"),
        # Decoded once, so what `resolve` sees is what Starlette will route.
        ("/products/caf%C3%A9", "/products/café"),
        ("/products/a%2520b", "/products/a%20b"),
    ],
)
def test_paths_are_canonicalised_before_they_are_approved(given, routed):
    from app.services.mcp.dispatch import canonical_path

    assert canonical_path(given) == routed


@pytest.mark.parametrize(
    "path",
    [
        "/orders/..%2F..%2Fauth%2Fme",  # encoded slash + dot segments
        "/orders/x/../../auth/me",  # httpx would fold these
        "/orders/./x",
        "/orders//x",
        "/orders/x/",
        "/orders/x%3Fy",  # `resolve` would cut at the decoded `?`
        "/orders/x%23y",
        "/orders/x%5C..",  # backslash
        "/orders/x%0Ay",  # control character
    ],
)
def test_paths_that_could_route_elsewhere_are_refused(path):
    from app.services.mcp.dispatch import DispatchError, canonical_path

    with pytest.raises(DispatchError):
        canonical_path(path)


# ─── Results the model can read ───────────────────────────────────────────────


def test_a_large_list_is_cut_by_items_and_stays_valid_json(monkeypatch):
    import json as _json

    from app.services.mcp import dispatch

    monkeypatch.setattr(dispatch, "MAX_RESULT_CHARS", 2_000)
    rows = [{"id": i, "name": f"item {i}", "price": "12.50"} for i in range(500)]

    kept, omitted = dispatch._fit(rows)
    assert isinstance(kept, list) and 0 < len(kept) < 500
    assert omitted == 500 - len(kept)
    assert len(_json.dumps(kept)) <= 2_000

    page, omitted = dispatch._fit({"total": 500, "items": rows})
    assert page["total"] == 500 and omitted == 500 - len(page["items"])

    small, omitted = dispatch._fit({"ok": True})
    assert small == {"ok": True} and omitted == 0


def test_search_terms_drop_filler_and_add_the_shops_words():
    terms = protocol._terms("how do I refund an order")
    flat = {w for forms in terms for w in forms}
    assert "refund" in flat and "order" in flat
    assert not flat & {"how", "do", "i", "an"}
    assert "inventory" in {w for forms in protocol._terms("stock") for w in forms}


def test_a_partial_match_still_ranks_and_full_coverage_ranks_higher():
    hay = {
        "path": "/orders/{order number}/refund",
        "summary": "refund an order",
        "tag": "orders",
        "description": "",
        "params": "",
    }
    both = protocol._score(protocol._terms("refund order"), hay)
    one = protocol._score(protocol._terms("refund customer"), hay)
    assert both > one > 0


def test_a_property_named_examples_survives_dereferencing():
    schema = {
        "type": "object",
        "properties": {"examples": {"type": "string"}},
        "examples": [{"x": 1}],
    }
    out = protocol._deref(schema, {}, 3, ())
    assert "examples" in out["properties"]
    assert "examples" not in out
