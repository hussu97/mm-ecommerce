"""Let a worker command ask for a Keeta item-availability reconcile.

`aggregator_worker_command.desired` was only ever a busy-mode shop state
(`closed` / `open`). The direct-portal availability loop
(`portal_availability`) hands the headed worker a second kind of job,
`keeta_item_status`, whose desired value is `reconcile`: the worker reads the
shop, asks the API for the plan against that read, and writes it.

Revision ID: 338_worker_command_reconcile
Revises: 337_modifier_link_requires_opt
Create Date: 2026-12-16
"""

from __future__ import annotations

from typing import Sequence, Union

from alembic import op

revision: str = "338_worker_command_reconcile"
down_revision: Union[str, None] = "337_modifier_link_requires_opt"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_constraint(
        "ck_aggregator_worker_command_desired",
        "aggregator_worker_command",
        type_="check",
    )
    op.create_check_constraint(
        "ck_aggregator_worker_command_desired",
        "aggregator_worker_command",
        "desired IN ('closed', 'open', 'reconcile')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM aggregator_worker_command WHERE desired = 'reconcile'")
    op.drop_constraint(
        "ck_aggregator_worker_command_desired",
        "aggregator_worker_command",
        type_="check",
    )
    op.create_check_constraint(
        "ck_aggregator_worker_command_desired",
        "aggregator_worker_command",
        "desired IN ('closed', 'open')",
    )
