"""The website loyalty programme: its settings, and the reward on an order.

`loyalty_settings` is the one row the console edits, and it is seeded with the
terms the shop agreed: every 4th website order takes AED 20 off the goods,
counting from 31 December 2026.

Progress is not stored. It is counted off `orders` on every read, so a
cancelled or undelivered order takes itself back out with nothing to undo. What
an order does keep is the reward it was given (`loyalty_discount_amount`) and
how many orders that reward cost at the time (`loyalty_orders_required`), so a
later change of terms never re-prices a reward already used.

Both columns are constant-default ADD COLUMNs, no table rewrite.

Revision ID: 340_loyalty_program
Revises: 339_delivery_quote_comparison
Create Date: 2026-12-31
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "340_loyalty_program"
down_revision: Union[str, None] = "339_delivery_quote_comparison"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "loyalty_settings",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("orders_required", sa.Integer(), nullable=False),
        sa.Column("reward_amount", sa.Numeric(10, 2), nullable=False),
        sa.Column("starts_on", sa.Date(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.CheckConstraint(
            "orders_required >= 2", name="ck_loyalty_settings_orders_required"
        ),
        sa.CheckConstraint(
            "reward_amount > 0", name="ck_loyalty_settings_reward_positive"
        ),
    )
    # Only into the empty table this migration just made, so it can never
    # overwrite terms somebody has edited in the console.
    op.execute(
        """
        INSERT INTO loyalty_settings
            (id, is_active, orders_required, reward_amount, starts_on)
        SELECT gen_random_uuid(), true, 4, 20.00, DATE '2026-12-31'
        WHERE NOT EXISTS (SELECT 1 FROM loyalty_settings)
        """
    )

    op.add_column(
        "orders",
        sa.Column(
            "loyalty_discount_amount",
            sa.Numeric(10, 2),
            nullable=False,
            server_default="0",
        ),
    )
    op.add_column(
        "orders", sa.Column("loyalty_orders_required", sa.Integer(), nullable=True)
    )
    # The rule "one or the other, never both", held by the table as well as by
    # the checkout.
    op.create_check_constraint(
        "ck_orders_loyalty_not_with_promo",
        "orders",
        "loyalty_discount_amount = 0 OR promo_code_used IS NULL",
    )
    op.create_index(
        "ix_orders_loyalty_reward",
        "orders",
        ["created_at"],
        postgresql_where=sa.text("loyalty_discount_amount > 0"),
    )


def downgrade() -> None:
    op.drop_index("ix_orders_loyalty_reward", table_name="orders")
    op.drop_constraint("ck_orders_loyalty_not_with_promo", "orders", type_="check")
    op.drop_column("orders", "loyalty_orders_required")
    op.drop_column("orders", "loyalty_discount_amount")
    op.drop_table("loyalty_settings")
