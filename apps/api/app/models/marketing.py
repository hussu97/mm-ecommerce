"""
Marketing: promotions — the counter's auto discounts and coupons.

Predefined discounts (`discounts`) and timed events (`timed_events`) were built
against the Foodics parity matrix, never populated in production, and dropped
in `307_drop_dead_tables`.

Gift cards, loyalty and house accounts used to live here too. All three were
fully built — models, ledgers, services, routers — and never wired into a single
selling path: no order ever earned a point, no payment ever drew down a balance.
A gift-card tender selected at the counter settled the check against nothing at
all. They were removed rather than left as a money-shaped hole waiting for
someone to pick them from a dropdown.
"""

from __future__ import annotations

import enum
import uuid
from datetime import date, datetime
from typing import Any, Literal

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Integer,
    Numeric,
    String,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, UUIDMixin


class ScheduleMixin:
    """Day/time/date windowing for a promotion."""

    from_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    to_date: Mapped[date | None] = mapped_column(Date, nullable=True)
    #: Minutes from midnight, so a window can cross midnight coherently.
    from_time: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    to_time: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1439")
    is_mon: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    is_tue: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    is_wed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    is_thu: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    is_fri: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    is_sat: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    is_sun: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")

    def runs_on(self, weekday: int) -> bool:
        """`weekday` is Python's Monday=0 convention."""
        return [
            self.is_mon,
            self.is_tue,
            self.is_wed,
            self.is_thu,
            self.is_fri,
            self.is_sat,
            self.is_sun,
        ][weekday]

    def runs_at(self, minutes_from_midnight: int) -> bool:
        if self.from_time <= self.to_time:
            return self.from_time <= minutes_from_midnight <= self.to_time
        # Window crosses midnight, e.g. 22:00 → 02:00.
        return (
            minutes_from_midnight >= self.from_time
            or minutes_from_midnight <= self.to_time
        )


class PromotionTypeEnum(str, enum.Enum):
    BASIC = "basic"
    ADVANCED = "advanced"


class PromotionTriggerEnum(str, enum.Enum):
    QUANTITY = "quantity"  # buy N items
    SPEND = "spend"  # spend N amount


class PromotionRewardEnum(str, enum.Enum):
    PERCENTAGE_OFF_PRODUCTS = "percentage_off_products"
    FIXED_OFF_PRODUCTS = "fixed_off_products"
    PERCENTAGE_OFF_ORDER = "percentage_off_order"
    FIXED_OFF_ORDER = "fixed_off_order"
    FIXED_PRICE = "fixed_price"
    FREE_PRODUCT = "free_product"


class Promotion(Base, UUIDMixin, TimestampMixin, ScheduleMixin):
    """
    A conditional offer — "buy 2 get 1 free", "10% off over 100 AED".

    Unlike a discount, a promotion applies itself when its condition is met
    rather than being chosen by the cashier.
    """

    __tablename__ = "promotions"
    __table_args__ = (
        # A branch runs a promotion one way or the other, never both.
        CheckConstraint(
            "NOT (auto_branch_ids && coupon_branch_ids)",
            name="ck_promotions_branch_modes_disjoint",
        ),
        CheckConstraint(
            "usage_limit IS NULL OR usage_limit > 0",
            name="ck_promotions_usage_limit_positive",
        ),
        CheckConstraint(
            "max_discount_amount IS NULL OR max_discount_amount > 0",
            name="ck_promotions_max_discount_positive",
        ),
        CheckConstraint(
            "employee_code_monthly_limit IS NULL OR employee_code_monthly_limit > 0",
            name="ck_promotions_employee_limit_positive",
        ),
    )

    name: Mapped[str] = mapped_column(String(150), nullable=False)
    name_localized: Mapped[str | None] = mapped_column(String(150), nullable=True)
    translations: Mapped[Any] = mapped_column(
        JSONB, nullable=False, server_default="{}"
    )
    type: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=PromotionTypeEnum.BASIC.value
    )
    trigger: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=PromotionTriggerEnum.SPEND.value
    )
    trigger_value: Mapped[Any] = mapped_column(
        Numeric(12, 2), nullable=False, server_default="0"
    )
    reward: Mapped[str] = mapped_column(String(40), nullable=False)
    reward_value: Mapped[Any] = mapped_column(
        Numeric(12, 4), nullable=False, server_default="0"
    )
    #: Products the trigger counts and/or the reward applies to; empty = any.
    trigger_product_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    reward_product_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    #: Categories an auto-apply order discount is confined to; empty = the whole
    #: order. When set, `auto_promotion_service` discounts only the lines whose
    #: product sits in one of these categories, as per-item `OrderDiscount` rows,
    #: rather than spreading one discount across the check — so "15% off counter
    #: orders" can be narrowed to "15% off cookies, brownies and cookie melts"
    #: without touching the rest of the basket. Read only for order-level auto
    #: rewards; ignored elsewhere, the same way `trigger_product_ids` is.
    category_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    branch_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    order_types: Mapped[Any] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default="{}"
    )
    #: The order channels this promotion may fire on — `OrderSourceEnum` values
    #: (`cashier`, `online`, `aggregator`, …). Empty = every channel.
    #:
    #: `order_types` already scopes the *fulfilment shape* (dine-in vs delivery);
    #: this scopes *who rang it up*, which is the axis that separates a walk-in at
    #: the register from a storefront or aggregator order sharing the same table.
    #: A counter-only promotion carries `["cashier"]` — the one source the POS
    #: itself creates — so the storefront and the aggregators never inherit it.
    sources: Mapped[Any] = mapped_column(
        ARRAY(String), nullable=False, default=list, server_default="{}"
    )
    #: Whether the pricing engine applies this promotion by itself, with no
    #: cashier action. An ordinary promotion is a rule the counter *may* invoke;
    #: an auto-apply one is a standing discount the register puts on every
    #: qualifying check — "every counter order is 15% off" — so it is enforced in
    #: `pos_order_service.recalculate`, not chosen from a menu.
    #:
    #: Only meaningful for an order-level reward (`percentage_off_order`,
    #: `fixed_off_order`) fired on a `spend` trigger: those are the rewards that
    #: reduce to one order-level `OrderDiscount` the engine can add unattended.
    #: The API refuses `auto_apply` on any other reward/trigger so the flag can
    #: never be set on a shape the engine will silently ignore.
    #:
    #: Kept for compatibility since the per-branch modes below: written by the
    #: API as `bool(auto_branch_ids)`. The engine reads the arrays, not this.
    auto_apply: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    #: The branches where the register applies this promotion by itself.
    #: Explicit — empty means *nowhere*, unlike `branch_ids`.
    auto_branch_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    #: The branches where it is a one-tap coupon the cashier chooses at the till
    #: (`Order.applied_coupon_promotion_id`). Explicit, and disjoint from
    #: `auto_branch_ids` (CHECK `ck_promotions_branch_modes_disjoint`).
    coupon_branch_ids: Mapped[list[uuid.UUID]] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=False, default=list, server_default="{}"
    )
    #: Lower number wins when several promotions could apply.
    priority: Mapped[int] = mapped_column(Integer, nullable=False, server_default="100")
    #: Stops a single check from stacking the same offer indefinitely.
    max_uses_per_order: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="1"
    )
    #: How many completed orders may carry this promotion in total, across every
    #: branch that runs it. Null = unlimited. A completed order is a sale that
    #: stands (`pos_reports._base._COMPLETED_SALE`: a closed counter check), so a
    #: draft, an open check or a void never uses one up. Once the count reaches
    #: the limit, `auto_promotion_service` stops offering the promotion.
    usage_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    #: The most a percentage reward takes off one check, in AED: "20%, up to
    #: 30". Null = uncapped. Applied only where the reward is one order-level
    #: discount (no `category_ids`); the API refuses it on a category-scoped
    #: promotion, where it would have to be shared out between lines.
    max_discount_amount: Mapped[Any | None] = mapped_column(
        Numeric(12, 2), nullable=True
    )
    #: A coupon that applies only with a staff member's personal code on the
    #: check (`User.employee_code`, `Order.employee_code_user_id`). At a
    #: `coupon_branch_ids` branch it runs in mode `employee` rather than
    #: `coupon`: the register asks for the code instead of applying on a tap,
    #: and a register build that predates the mode never offers it.
    requires_employee_code: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false"
    )
    #: How many completed checks one staff code may discount per calendar
    #: month (by business date). Null = unlimited. Counted from the orders
    #: themselves, like `usage_limit`, so a void never uses one up.
    employee_code_monthly_limit: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="true"
    )
    deleted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    def matches_order(
        self,
        *,
        source: str | None,
        branch_id: uuid.UUID | None,
        order_type: str | None,
    ) -> bool:
        """
        Whether this promotion's channel/branch/type scope covers an order.

        Scope only — the caller still checks `is_active`, `deleted_at`, the
        schedule (`runs_on`/`runs_at`) and the spend trigger. Kept here so the
        "empty array means everything" rule lives with the columns it reads.
        """
        if self.deleted_at is not None or not self.is_active:
            return False
        if self.sources and source not in self.sources:
            return False
        if self.branch_ids and branch_id not in self.branch_ids:
            return False
        if self.order_types and order_type not in self.order_types:
            return False
        return True

    def applies_at(
        self, branch_id: uuid.UUID | None
    ) -> Literal["auto", "coupon", "employee"] | None:
        """How this promotion runs at `branch_id`: `auto`, `coupon`, `employee`
        (a coupon that needs a staff code) or not at all."""
        if branch_id is None:
            return None
        if branch_id in (self.auto_branch_ids or []):
            return "auto"
        if branch_id in (self.coupon_branch_ids or []):
            return "employee" if self.requires_employee_code else "coupon"
        return None

    def __repr__(self) -> str:
        return f"<Promotion {self.name}>"
