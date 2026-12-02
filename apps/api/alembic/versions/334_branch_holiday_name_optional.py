"""A branch holiday no longer needs a name.

`branch_holidays.name` becomes nullable: picking the date is enough to close the
branch for the day. The name stays as an optional label ("Eid al-Fitr") for the
admin list and the audit trail.

Revision ID: 334_branch_holiday_name_optional
Revises: 333_misc_category_pnl_excluded
Create Date: 2026-12-02
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

revision: str = "334_branch_holiday_name_optional"
down_revision: Union[str, None] = "333_misc_category_pnl_excluded"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column(
        "branch_holidays",
        "name",
        existing_type=sa.String(length=120),
        nullable=True,
    )


def downgrade() -> None:
    op.execute("UPDATE branch_holidays SET name = 'Holiday' WHERE name IS NULL")
    op.alter_column(
        "branch_holidays",
        "name",
        existing_type=sa.String(length=120),
        nullable=False,
    )
