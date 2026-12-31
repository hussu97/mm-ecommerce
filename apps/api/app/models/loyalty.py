from __future__ import annotations

from datetime import date
from typing import Any

from sqlalchemy import Boolean, CheckConstraint, Date, Integer, Numeric
from sqlalchemy.orm import Mapped, mapped_column

from .base import Base, TimestampMixin, UUIDMixin


class LoyaltySettings(Base, UUIDMixin, TimestampMixin):
    """
    The terms of the website loyalty programme. One row, edited in the console.

    Only the terms live here. Nobody's progress is stored anywhere: it is
    counted off `orders` by `loyalty_service`, which is what makes a cancelled
    order take itself back out.
    """

    __tablename__ = "loyalty_settings"
    __table_args__ = (
        CheckConstraint(
            "orders_required >= 2", name="ck_loyalty_settings_orders_required"
        ),
        CheckConstraint(
            "reward_amount > 0", name="ck_loyalty_settings_reward_positive"
        ),
    )

    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="false"
    )
    #: Every how many orders the reward lands. 4 means the 4th, 8th, 12th…
    orders_required: Mapped[int] = mapped_column(Integer, nullable=False, default=4)
    #: AED off the goods. Never off a fee, and never more than the goods cost.
    reward_amount: Mapped[Any] = mapped_column(
        Numeric(10, 2), nullable=False, default=20
    )
    #: The first trading day, on the shop's clock, whose orders count.
    starts_on: Mapped[date] = mapped_column(Date, nullable=False)
