"""
The MCP server's OAuth state: who registered, who said yes, and what is live.

Three tables, because they have three lifetimes:

* `McpClient` — an application that registered itself (RFC 7591 dynamic client
  registration). Anyone may register; registering grants nothing. What a client
  can reach is decided per user, on the consent screen, and recorded as a grant.
* `McpAuthorizationCode` — the one-time code a user's "Allow" produces. Lives
  for minutes, is exchanged once, and is bound to the PKCE challenge, the
  redirect URI and the user who approved it.
* `McpGrant` — one live connection: one user, one client, one access/refresh
  token pair. Revoking the row ends the connection. Tokens are opaque and only
  their SHA-256 digests are stored, the same rule as device and refresh tokens:
  they are high-entropy, so a fast digest is the right primitive and a leaked
  table leaks no usable credential.

A grant carries no permissions of its own. Every call made through it runs as
its user, through the user's role, re-read on every request — so a role edit,
a deactivation or a password change bites on the next tool call.
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, UUIDMixin, utcnow

#: The scope strings a grant may hold, space-separated in OAuth's way. Mirrored
#: by the CHECKs in migration `336_mcp_oauth`.
MCP_SCOPES = ("read", "write")
_SCOPE_CHECK = "scope IN ('read', 'read write')"


class McpClient(UUIDMixin, Base):
    __tablename__ = "mcp_clients"

    #: The public identifier the client sends (`client_id`). Random, not the
    #: row id, so the table's primary key never leaves the database.
    client_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    #: Self-declared and therefore untrusted — shown on the consent screen next
    #: to the redirect host, which is the part that actually decides where a
    #: code is delivered.
    client_name: Mapped[str] = mapped_column(String(200), nullable=False)
    redirect_uris: Mapped[list[str]] = mapped_column(JSONB, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class McpAuthorizationCode(UUIDMixin, Base):
    __tablename__ = "mcp_authorization_codes"
    __table_args__ = (
        CheckConstraint(_SCOPE_CHECK, name="ck_mcp_authorization_codes_scope"),
    )

    code_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    client_pk: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mcp_clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    #: Exactly as sent to the authorization endpoint: the token request must
    #: repeat it byte for byte (RFC 6749 §4.1.3).
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    #: BASE64URL(SHA-256(code_verifier)) — S256 is the only method accepted.
    code_challenge: Mapped[str] = mapped_column(String(128), nullable=False)
    scope: Mapped[str] = mapped_column(String(20), nullable=False)
    #: The RFC 8707 resource the client asked for, carried onto the grant.
    resource: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    #: Set on exchange. A second exchange of the same code is the signature of a
    #: stolen code, and revokes the grant the first one produced (§4.1.2).
    used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    grant_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mcp_grants.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )


class McpGrant(UUIDMixin, Base):
    __tablename__ = "mcp_grants"
    __table_args__ = (CheckConstraint(_SCOPE_CHECK, name="ck_mcp_grants_scope"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    client_pk: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mcp_clients.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    scope: Mapped[str] = mapped_column(String(20), nullable=False)
    resource: Mapped[str | None] = mapped_column(Text, nullable=True)

    access_token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False
    )
    access_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    refresh_token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False
    )
    refresh_expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, nullable=False
    )
    #: Throttled stamp of the last authenticated MCP request, written on a
    #: session of its own (it must survive a tool call that rolls back).
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    @property
    def can_write(self) -> bool:
        return "write" in self.scope.split()


class McpSpentRefreshToken(UUIDMixin, Base):
    """A refresh token a connection has already rotated past.

    Presented again after the grace window it can only be a copy — the client
    holds its successor — so the connection is revoked. Every spent token is
    kept (for the token's own lifetime, then purged), not just the last one: a
    thief who rotates a stolen token twice must not make the original harmless.
    """

    __tablename__ = "mcp_spent_refresh_tokens"

    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    grant_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("mcp_grants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    spent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
