"""How the MCP token endpoint reads a client's parameters.

Muse (2026-12-15) approved fine but its code exchange came back "Unknown
client": the endpoint only read `client_id` from a form body. These pin the two
other places clients put it.
"""

from __future__ import annotations

import base64

from app.api.v1.mcp import client_id_from_basic, token_params_from_json


def _basic(user: str, password: str = "") -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


class TestClientIdFromBasic:
    def test_reads_id_with_empty_secret(self):
        assert client_id_from_basic(_basic("mcp_abc")) == "mcp_abc"

    def test_reads_id_with_a_secret(self):
        assert client_id_from_basic(_basic("mcp_abc", "ignored")) == "mcp_abc"

    def test_url_decodes_the_id(self):
        assert client_id_from_basic(_basic("mcp_a%2Db")) == "mcp_a-b"

    def test_scheme_is_case_insensitive(self):
        assert (
            client_id_from_basic(_basic("mcp_abc").replace("Basic", "basic"))
            == "mcp_abc"
        )

    def test_ignores_other_schemes_and_garbage(self):
        assert client_id_from_basic(None) is None
        assert client_id_from_basic("") is None
        assert client_id_from_basic("Bearer mcp_abc") is None
        assert client_id_from_basic("Basic !!!not-base64!!!") is None
        assert client_id_from_basic("Basic ") is None
        assert client_id_from_basic(_basic("")) is None


class TestTokenParamsFromJson:
    def test_reads_string_fields(self):
        raw = (
            b'{"grant_type": "authorization_code", "client_id": "mcp_abc", "code": "c"}'
        )
        assert token_params_from_json(raw) == {
            "grant_type": "authorization_code",
            "client_id": "mcp_abc",
            "code": "c",
        }

    def test_drops_non_string_values(self):
        assert token_params_from_json(b'{"client_id": 5, "code": "c"}') == {"code": "c"}

    def test_bad_or_non_object_body_is_empty(self):
        assert token_params_from_json(b"not json") == {}
        assert token_params_from_json(b"[1, 2]") == {}
        assert token_params_from_json(b"") == {}
