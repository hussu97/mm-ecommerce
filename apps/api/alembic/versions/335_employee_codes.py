"""Employee discount codes at the counter.

Every POS staff member gets a personal code — their first name and three digits
(`adar977`). At the register it is a coupon chip that asks for the code; the
code names the staff member the discount was given to, and the promotion it
unlocks carries the discount itself.

Schema:

* `promotions.max_discount_amount` — the most a percentage reward may take off
  a check (AED). Null = uncapped, which is every promotion before this.
* `promotions.requires_employee_code` — a coupon that only applies with a
  valid staff code on the check (wire mode `employee`).
* `promotions.employee_code_monthly_limit` — how many completed checks one code
  may discount per calendar month. Null = unlimited.
* `users.employee_code` — the staff member's code, lowercase, unique.
* `orders.employee_code_user_id` — whose code the check carries.
* `order_discounts.maximum_amount` — the cap, carried on the row so a re-price
  from the rows caps exactly as the engine did.

Content (CLAUDE.md rule 7 — it has to land with the deploy):

* the "Employee 20%" promotion: 20% off the whole counter check, capped at
  30 AED, 10 uses per code per month, a code-gated coupon at every live
  branch. Inserted under a fixed id and only if that id is absent, so an edit
  in the console is never fought.
* a code for each staff member who signs in to the POS, written only where the
  account still has none and nobody else holds the code.

Revision ID: 335_employee_codes
Revises: 334_branch_holiday_name_optional
Create Date: 2026-12-10
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID

from alembic import op

revision: str = "335_employee_codes"
down_revision: Union[str, None] = "334_branch_holiday_name_optional"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Mirrored by `app.services.pos.employee_code_service.CODE_PATTERN`.
CODE_PATTERN = "^[a-z]+[0-9]{3}$"

EMPLOYEE_PROMOTION_ID = "c9ddac53-ca58-4ce6-9b69-c33c506cdde0"

#: The POS staff (a PIN on file) on 2026-12-10, less the test account.
STAFF_CODES: tuple[tuple[str, str], ...] = (
    ("de8cf96a-04f6-4aed-900b-9618910d36be", "adar977"),
    ("5ab28b39-c03b-4ea1-8aff-ac17f96c76d2", "fahim135"),
    ("3672d182-345b-47b3-b5b1-65d8d23e37de", "fatema447"),
    ("aa7cb7d8-9646-4708-a385-e9198f8f52a6", "hussain304"),
    ("129ff3ff-b37a-4ef4-a079-1adf63595b05", "joseph256"),
    ("bf68ff2f-1f73-4f31-a422-592a228592e3", "kevin754"),
    ("b8bfbb58-e795-440e-8f44-20048aabf0aa", "mariam295"),
    ("99c60c12-f73d-4c03-a8b2-28424ae421a2", "michelle319"),
)


def upgrade() -> None:
    op.add_column(
        "promotions",
        sa.Column("max_discount_amount", sa.Numeric(12, 2), nullable=True),
    )
    op.add_column(
        "promotions",
        sa.Column(
            "requires_employee_code",
            sa.Boolean(),
            nullable=False,
            server_default="false",
        ),
    )
    op.add_column(
        "promotions",
        sa.Column("employee_code_monthly_limit", sa.Integer(), nullable=True),
    )
    op.create_check_constraint(
        "ck_promotions_max_discount_positive",
        "promotions",
        "max_discount_amount IS NULL OR max_discount_amount > 0",
    )
    op.create_check_constraint(
        "ck_promotions_employee_limit_positive",
        "promotions",
        "employee_code_monthly_limit IS NULL OR employee_code_monthly_limit > 0",
    )

    op.add_column(
        "users", sa.Column("employee_code", sa.String(length=40), nullable=True)
    )
    op.create_unique_constraint("uq_users_employee_code", "users", ["employee_code"])
    op.create_check_constraint(
        "ck_users_employee_code_format",
        "users",
        f"employee_code IS NULL OR employee_code ~ '{CODE_PATTERN}'",
    )

    op.add_column(
        "orders",
        sa.Column(
            "employee_code_user_id",
            UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_orders_employee_code_user",
        "orders",
        ["employee_code_user_id", "business_date"],
        postgresql_where=sa.text("employee_code_user_id IS NOT NULL"),
    )

    op.add_column(
        "order_discounts",
        sa.Column("maximum_amount", sa.Numeric(12, 2), nullable=True),
    )

    # ── Content ──────────────────────────────────────────────────────────────
    op.execute(
        sa.text(
            """
            INSERT INTO promotions (
                id, name, translations, type, trigger, trigger_value, reward,
                reward_value, sources, coupon_branch_ids, priority,
                max_discount_amount, requires_employee_code,
                employee_code_monthly_limit, is_active, created_at, updated_at
            )
            SELECT
                CAST(:id AS uuid), 'Employee 20%', '{}'::jsonb, 'basic', 'spend',
                0, 'percentage_off_order', 20, ARRAY['cashier']::varchar[],
                COALESCE(
                    ARRAY(
                        SELECT b.id FROM branches b
                        WHERE b.is_active AND b.deleted_at IS NULL
                        ORDER BY b.name
                    ),
                    '{}'
                ),
                100, 30, true, 10, true, now(), now()
            WHERE NOT EXISTS (
                SELECT 1 FROM promotions WHERE id = CAST(:id AS uuid)
            )
            """
        ).bindparams(id=EMPLOYEE_PROMOTION_ID)
    )
    for user_id, code in STAFF_CODES:
        op.execute(
            sa.text(
                """
                UPDATE users SET employee_code = :code
                WHERE id = CAST(:user_id AS uuid)
                  AND employee_code IS NULL
                  AND NOT EXISTS (SELECT 1 FROM users WHERE employee_code = :code)
                """
            ).bindparams(user_id=user_id, code=code)
        )


def downgrade() -> None:
    op.execute(
        sa.text("DELETE FROM promotions WHERE id = CAST(:id AS uuid)").bindparams(
            id=EMPLOYEE_PROMOTION_ID
        )
    )
    op.drop_column("order_discounts", "maximum_amount")
    op.drop_index("ix_orders_employee_code_user", table_name="orders")
    op.drop_column("orders", "employee_code_user_id")
    op.drop_constraint("ck_users_employee_code_format", "users", type_="check")
    op.drop_constraint("uq_users_employee_code", "users", type_="unique")
    op.drop_column("users", "employee_code")
    op.drop_constraint(
        "ck_promotions_employee_limit_positive", "promotions", type_="check"
    )
    op.drop_constraint(
        "ck_promotions_max_discount_positive", "promotions", type_="check"
    )
    op.drop_column("promotions", "employee_code_monthly_limit")
    op.drop_column("promotions", "requires_employee_code")
    op.drop_column("promotions", "max_discount_amount")
