"""A modifier group offered only when another group's option is picked.

`product_modifiers.requires_option_id`: when set, the group is shown — and may
be picked from — only when that option (one of another group's on the same
product) is in the selection. The first use is the Christmas box sleeve, which
fits only the nine-piece box: "9 Pieces" in the quantity group unlocks it.

Null, every existing row, is the old behaviour: always offered.

ON DELETE CASCADE, not SET NULL: if the unlocking option is deleted the link
goes with it. SET NULL would silently turn "only with 9 Pieces" into "with any
size", which sells a sleeve onto a box it does not fit.

No CHECK can say "the option belongs to another group of the same product" —
that is a cross-table rule — so `product_service` enforces it on write.

Revision ID: 337_modifier_link_requires_opt
Revises: 336_mcp_oauth
Create Date: 2026-12-15
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "337_modifier_link_requires_opt"
down_revision: Union[str, None] = "336_mcp_oauth"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "product_modifiers",
        sa.Column(
            "requires_option_id",
            UUID(as_uuid=True),
            sa.ForeignKey("modifier_options.id", ondelete="CASCADE"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_product_modifiers_requires_option_id",
        "product_modifiers",
        ["requires_option_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_product_modifiers_requires_option_id", "product_modifiers")
    op.drop_column("product_modifiers", "requires_option_id")
