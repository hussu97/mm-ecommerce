"""
Employee discount codes — the staff code an `employee` coupon asks for.

Every POS staff member carries a personal code (`User.employee_code`): their
first name and three digits, lowercase (`adar977`). The discount itself lives on
a promotion with `requires_employee_code` — "Employee 20%, up to 30 AED, 10 a
month" — and the code says *whose* discount a check is using. One promotion and
many codes, so the shop changes the offer in one place and nobody's code moves.

What a code must pass to discount a check, in one place (`check`):

* it names an active staff account;
* the promotion runs as an employee coupon at the check's branch;
* the account has used it on fewer than `employee_code_monthly_limit`
  completed checks this calendar month (by business date), not counting the
  check being priced.

Usage is counted from the orders themselves — completed, carrying the
promotion's discount and the staff member's id — exactly as
`auto_promotion_service.usage_counts` counts a promotion's overall limit, so a
voided check gives the use back with nothing to decrement. The same race is
accepted for the same reason: two tills using a code's last use at once can
both complete. The second shows up as a pricing mismatch at ingest (local-first)
or simply loses the discount on its next re-price (server flow), never silently.

Everything a cashier types is normalised first (`normalise`): trimmed,
lowercased, inner spaces removed — "  Adar 977 " is `adar977`.
"""

from __future__ import annotations

import re
import secrets
import uuid
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import UnprocessableError
from app.models.branch import Branch
from app.models.marketing import Promotion
from app.models.order import Order
from app.models.pos_order import DiscountSourceEnum, OrderDiscount
from app.models.user import User
from app.services.pos import business_day_service
from app.services.pos.pos_reports._base import _COMPLETED_SALE

#: Mirrored by the CHECK `ck_users_employee_code_format` (migration 335).
CODE_PATTERN = re.compile(r"^[a-z]+[0-9]{3}$")

#: A first name is cut to this many letters, so a code stays typeable.
_MAX_NAME_LETTERS = 20

#: Attempts at a free code before widening the name with the staff number.
_ATTEMPTS = 40


def normalise(raw: str | None) -> str:
    """What the cashier typed, as a code: trimmed, lowercased, no spaces."""
    return re.sub(r"\s+", "", raw or "").lower()


def first_name(display_name: str | None, email: str | None = None) -> str:
    """The letters a code starts with: the first word of the display name,
    ASCII letters only, lowercase — the email's local part when the name has
    none. `staff` if neither yields a letter."""
    for source in (display_name or "", (email or "").split("@")[0]):
        for word in source.split():
            letters = re.sub(r"[^a-z]", "", word.lower())
            if letters:
                return letters[:_MAX_NAME_LETTERS]
    return "staff"


async def _taken(db: AsyncSession, code: str) -> bool:
    return (
        await db.execute(select(User.id).where(User.employee_code == code))
    ).first() is not None


async def generate(db: AsyncSession, user: User) -> str:
    """A free code for `user`: first name + three random digits (100–999).

    Nine hundred codes per first name. Should one ever fill up, the name grows
    an `x` (`adarx412`) rather than the loop running forever."""
    name = first_name(user.display_name, user.email)
    for prefix in (name, f"{name}x", f"{name}xx"):
        for _ in range(_ATTEMPTS):
            code = f"{prefix}{secrets.randbelow(900) + 100}"
            if not await _taken(db, code):
                return code
    raise UnprocessableError("Could not find a free employee code")


async def ensure_code(db: AsyncSession, user: User) -> str:
    """`user`'s code, generating one if they have none. Flushes."""
    if not user.employee_code:
        user.employee_code = await generate(db, user)
        await db.flush()
    return user.employee_code


def month_of(business_date: str) -> tuple[str, str]:
    """The first and last possible business dates of `business_date`'s month,
    as the strings `orders.business_date` holds (`YYYY-MM-DD`)."""
    prefix = business_date[:7]
    return f"{prefix}-01", f"{prefix}-31"


async def uses_in_month(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    promotion_id: uuid.UUID,
    business_date: str,
    exclude_order_id: uuid.UUID | None = None,
) -> int:
    """Completed checks this month that carry `user_id`'s code AND the
    promotion's discount — a code entered on a check the promotion then did
    not apply to (a manual discount took over) uses nothing."""
    first, last = month_of(business_date)
    discounted = (
        select(OrderDiscount.id)
        .where(
            OrderDiscount.order_id == Order.id,
            OrderDiscount.source == DiscountSourceEnum.PROMOTION.value,
            OrderDiscount.reference_id == promotion_id,
        )
        .exists()
    )
    stmt = select(func.count(Order.id)).where(
        Order.employee_code_user_id == user_id,
        Order.business_date >= first,
        Order.business_date <= last,
        _COMPLETED_SALE,
        discounted,
    )
    if exclude_order_id is not None:
        stmt = stmt.where(Order.id != exclude_order_id)
    return int((await db.execute(stmt)).scalar_one())


@dataclass(frozen=True)
class CodeCheck:
    """A code that checked out, and how much of the month it has left."""

    user: User
    code: str
    used_this_month: int
    monthly_limit: int | None

    @property
    def remaining(self) -> int | None:
        if self.monthly_limit is None:
            return None
        return max(self.monthly_limit - self.used_this_month, 0)


async def find(db: AsyncSession, code: str) -> User | None:
    """The active staff account holding `code` (already normalised)."""
    if not CODE_PATTERN.match(code):
        return None
    user = (
        await db.execute(select(User).where(User.employee_code == code))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        return None
    return user


async def check(
    db: AsyncSession,
    *,
    raw_code: str | None,
    promotion: Promotion,
    branch: Branch,
    business_date: str | None = None,
    exclude_order_id: uuid.UUID | None = None,
) -> CodeCheck:
    """Everything a typed code must pass, or `UnprocessableError` in words the
    cashier can read out. `business_date` defaults to the branch's today."""
    if promotion.deleted_at is not None or not promotion.is_active:
        raise UnprocessableError("The employee discount is switched off")
    if promotion.applies_at(branch.id) != "employee":
        raise UnprocessableError("The employee discount does not run at this branch")
    code = normalise(raw_code)
    if not code:
        raise UnprocessableError("Enter the employee code")
    user = await find(db, code)
    if user is None:
        raise UnprocessableError("That employee code is not valid")
    if business_date is None:
        business_date = await business_day_service.current_business_date(db, branch)
    limit = promotion.employee_code_monthly_limit
    used = await uses_in_month(
        db,
        user_id=user.id,
        promotion_id=promotion.id,
        business_date=business_date,
        exclude_order_id=exclude_order_id,
    )
    if limit is not None and used >= limit:
        raise UnprocessableError(
            f"{user.display_name or code} has used all {limit} employee "
            "discounts this month"
        )
    return CodeCheck(user=user, code=code, used_this_month=used, monthly_limit=limit)


async def order_code_ok(
    db: AsyncSession, order: Order, promotion_id: uuid.UUID
) -> bool:
    """Whether the staff code on `order` may discount it with the promotion:
    the account is still active and holds a code, and this month's uses —
    other than this check — are under the limit. What `choose` is told as
    `employee_code_ok`; a no on a check that had the discount takes it off."""
    user_id = getattr(order, "employee_code_user_id", None)
    if user_id is None:
        return False
    user = await db.get(User, user_id)
    if user is None or not user.is_active or not user.employee_code:
        return False
    promotion = await db.get(Promotion, promotion_id)
    if promotion is None:
        return False
    limit = promotion.employee_code_monthly_limit
    if limit is None:
        return True
    business_date = order.business_date
    if business_date is None:
        branch = await db.get(Branch, order.branch_id) if order.branch_id else None
        if branch is None:
            return False
        business_date = await business_day_service.current_business_date(db, branch)
    used = await uses_in_month(
        db,
        user_id=user_id,
        promotion_id=promotion_id,
        business_date=business_date,
        exclude_order_id=order.id,
    )
    return used < limit


__all__ = [
    "CODE_PATTERN",
    "CodeCheck",
    "check",
    "ensure_code",
    "find",
    "first_name",
    "generate",
    "month_of",
    "normalise",
    "order_code_ok",
    "uses_in_month",
]
