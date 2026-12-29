"""Keep both quotes when a zone is priced between noon Send and a Slider bike.

`order_deliveries.quoted_cost` holds only the winner's price, so after
MM-20261229-001 nobody could say what Slider had quoted. A plain nullable ADD
COLUMN, no table rewrite and no backfill: the losing quote was never stored.

Revision ID: 339_delivery_quote_comparison
Revises: 338_worker_command_reconcile
Create Date: 2026-12-29
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision: str = "339_delivery_quote_comparison"
down_revision: Union[str, None] = "338_worker_command_reconcile"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "order_deliveries",
        sa.Column("quote_comparison", JSONB(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("order_deliveries", "quote_comparison")
