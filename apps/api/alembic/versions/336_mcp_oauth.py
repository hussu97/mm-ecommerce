"""OAuth state for the MCP server (Claude acting as a signed-in staff member).

* `mcp_clients` — dynamically registered OAuth clients (RFC 7591).
* `mcp_authorization_codes` — one-time codes from the consent screen, bound to
  a PKCE challenge, a redirect URI and the approving user.
* `mcp_grants` — live connections: one user, one client, one opaque
  access/refresh pair stored as SHA-256 digests.

Scope is a lifecycle-free vocabulary — `read`, or `read write` — held by a
CHECK (CLAUDE.md rule 6), mirrored in `app/models/mcp.py`.

No content: the `mcp.connect` permission is new and is granted to no role here.
Console admins hold every permission already (`User.can`), and anybody else is
opted in by whoever edits roles, which is the point of it being a permission.

Revision ID: 336_mcp_oauth
Revises: 335_employee_codes
Create Date: 2026-12-12
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

from alembic import op

revision: str = "336_mcp_oauth"
down_revision: Union[str, None] = "335_employee_codes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

SCOPE_CHECK = "scope IN ('read', 'read write')"


def upgrade() -> None:
    op.create_table(
        "mcp_clients",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("client_id", sa.String(64), nullable=False, unique=True),
        sa.Column("client_name", sa.String(200), nullable=False),
        sa.Column("redirect_uris", JSONB, nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
    )

    op.create_table(
        "mcp_grants",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "client_pk",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_clients.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("resource", sa.Text, nullable=True),
        sa.Column("access_token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("access_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("refresh_token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("refresh_expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(SCOPE_CHECK, name="ck_mcp_grants_scope"),
    )
    op.create_index("ix_mcp_grants_user_id", "mcp_grants", ["user_id"])
    op.create_index("ix_mcp_grants_client_pk", "mcp_grants", ["client_pk"])

    op.create_table(
        "mcp_spent_refresh_tokens",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("token_hash", sa.String(64), nullable=False, unique=True),
        sa.Column(
            "grant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_grants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("spent_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_mcp_spent_refresh_tokens_grant_id",
        "mcp_spent_refresh_tokens",
        ["grant_id"],
    )

    op.create_table(
        "mcp_authorization_codes",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("code_hash", sa.String(64), nullable=False, unique=True),
        sa.Column(
            "client_pk",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_clients.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("redirect_uri", sa.Text, nullable=False),
        sa.Column("code_challenge", sa.String(128), nullable=False),
        sa.Column("scope", sa.String(20), nullable=False),
        sa.Column("resource", sa.Text, nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "grant_id",
            UUID(as_uuid=True),
            sa.ForeignKey("mcp_grants.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(SCOPE_CHECK, name="ck_mcp_authorization_codes_scope"),
    )
    # Every FK leads an index (`test_fk_indexes.py`): the CASCADE from a deleted
    # user or client, and the SET NULL from a deleted grant, would otherwise
    # scan. Plain, not CONCURRENTLY — the tables are created empty right here.
    for column in ("client_pk", "user_id", "grant_id"):
        op.create_index(
            f"ix_mcp_authorization_codes_{column}", "mcp_authorization_codes", [column]
        )


def downgrade() -> None:
    op.drop_table("mcp_authorization_codes")
    op.drop_index("ix_mcp_grants_client_pk", table_name="mcp_grants")
    op.drop_index(
        "ix_mcp_spent_refresh_tokens_grant_id", table_name="mcp_spent_refresh_tokens"
    )
    op.drop_table("mcp_spent_refresh_tokens")
    op.drop_index("ix_mcp_grants_user_id", table_name="mcp_grants")
    op.drop_table("mcp_grants")
    op.drop_table("mcp_clients")
