"""The admin console's side of the MCP server: the consent screen and the list
of connected apps. The OAuth and JSON-RPC wire formats are fixed by their RFCs
and the MCP spec, and are not modelled here."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class McpAuthorizationParams(BaseModel):
    """The authorization-endpoint query string, relayed by the consent page."""

    response_type: str = Field(max_length=20)
    client_id: str = Field(max_length=64)
    redirect_uri: str = Field(max_length=500)
    code_challenge: str = Field(max_length=128)
    code_challenge_method: str = Field(max_length=10)
    state: str | None = Field(default=None, max_length=1000)
    scope: str | None = Field(default=None, max_length=200)
    resource: str | None = Field(default=None, max_length=500)


class McpAuthorizationPreview(BaseModel):
    """What the consent screen shows before the person decides."""

    client_name: str
    #: Where the code will be delivered — the fact that decides who gets access.
    redirect_host: str
    #: ``claude``: one of Claude's own hosts. ``this_computer``: a loopback
    #: listener — Claude Code, or any other program on the person's machine.
    #: ``other``: anyone else. The page words its warning from this.
    redirect_kind: Literal["claude", "this_computer", "other"]
    write_requested: bool
    #: False when the person's role lacks `mcp.connect`; the page says so and
    #: offers only Deny.
    can_connect: bool
    user_email: str


class McpAuthorizationDecision(McpAuthorizationParams):
    approve: bool
    #: Grant the `write` scope too. Ignored when `approve` is false.
    allow_write: bool = False


class McpAuthorizationRedirect(BaseModel):
    """Where to send the browser: back to the client with a code, or with
    `error=access_denied`."""

    redirect_to: str


class McpConnectionResponse(BaseModel):
    id: uuid.UUID
    client_name: str
    redirect_host: str
    scope: str
    created_at: datetime
    last_used_at: datetime | None
