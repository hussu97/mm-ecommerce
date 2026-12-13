"""Promotions: the counter's auto discounts and coupons."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.deps import get_db
from app.core.exceptions import UnprocessableError
from app.core.permissions import require, require_any
from app.models import Promotion
from app.models.branch import Branch
from app.models.user import User
from app.schemas.marketing import (  # noqa: F401 — re-exported for older imports
    AvailablePromotionResponse,
    EmployeeCodeCheckRequest,
    EmployeeCodeCheckResponse,
    PromotionCreate,
    PromotionResponse,
    PromotionUpdate,
    PromotionUsageResponse,
    check_branch_modes,
    check_employee_fields,
)
from app.services.inventory.access_service import assert_branch_access
from app.services.pos import auto_promotion_service, employee_code_service

from .pos_config import build_crud_router

# A sixth copy of the `_require(user, permission)` helper used to sit here, and
# it was the strangest of the six: nothing in this file ever called it. Every
# route below is built by `build_crud_router`, which gates reads on
# `get_current_active_user` and writes on `get_admin_user` — so the copy was a
# permission check that looked like protection and enforced nothing.
#
# That is the failure mode `app.core.permissions` exists to end. A check written
# out imperatively per router can be forgotten (`pos_orders.add_item` shipped as
# a hole for exactly that reason) or, as here, written and never wired up, and
# neither shows up in a grep for "which routes demand what". The five live
# copies became `require(...)`/`ensure(...)`; this dead one is simply gone.
# Should promotions ever need finer gating than "admin", they take a
# `Depends(require("marketing.<thing>"))` like everybody else.


# ─── Promotions ───────────────────────────────────────────────────────────────


def _prepare_promotion_write(
    payload: dict[str, Any], entity: Promotion | None
) -> dict[str, Any]:
    """Check the merged row's branch modes and keep `auto_apply` in step.

    The schemas validate what a payload can see; a partial update can still
    produce an incoherent row (coupon branches added to a promotion whose stored
    auto list already names that branch), so the rules run again here against
    the row as it will be stored.

    `auto_apply` is a compatibility column, always written as
    `bool(auto_branch_ids)`. A legacy `auto_apply: false` with no branch list
    turns the promotion off at every auto branch; `auto_apply: true` with no
    branch list is refused, because it no longer says *where*.
    """

    def merged(field: str, default: Any) -> Any:
        if field in payload:
            return payload[field]
        return getattr(entity, field, default) if entity is not None else default

    extra: dict[str, Any] = {}
    auto_ids = merged("auto_branch_ids", []) or []
    if "auto_branch_ids" not in payload and payload.get("auto_apply") is False:
        auto_ids = []
        extra["auto_branch_ids"] = []
    if payload.get("auto_apply") is True and not auto_ids:
        raise UnprocessableError(
            "auto_apply needs the branches it runs at — set auto_branch_ids"
        )
    try:
        check_branch_modes(
            auto_branch_ids=auto_ids,
            coupon_branch_ids=merged("coupon_branch_ids", []) or [],
            reward=merged("reward", None),
            trigger=merged("trigger", "spend"),
            sources=merged("sources", []) or [],
        )
        check_employee_fields(
            max_discount_amount=merged("max_discount_amount", None),
            requires_employee_code=bool(merged("requires_employee_code", False)),
            employee_code_monthly_limit=merged("employee_code_monthly_limit", None),
            reward=merged("reward", None),
            category_ids=merged("category_ids", []) or [],
            auto_branch_ids=auto_ids,
        )
    except ValueError as exc:
        raise UnprocessableError(str(exc)) from exc
    extra["auto_apply"] = bool(auto_ids)
    return extra


promotions_router = build_crud_router(
    model=Promotion,
    create_schema=PromotionCreate,
    update_schema=PromotionUpdate,
    response_schema=PromotionResponse,
    entity_type="promotion",
    prepare_write=_prepare_promotion_write,
)


#: Usage against each promotion's limit, mounted at `/promotions` AHEAD of the
#: CRUD router so `/promotions/usage` isn't read as `/promotions/{id}`.
promotion_usage_router = APIRouter()


@promotion_usage_router.get("/usage", response_model=list[PromotionUsageResponse])
async def promotion_usage(
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require_any("pos.register.access", "admin.settings.manage")),
):
    """Completed orders that carried each live promotion, against its limit."""
    promos = list(
        (await db.execute(select(Promotion).where(Promotion.deleted_at.is_(None))))
        .scalars()
        .all()
    )
    used = await auto_promotion_service.usage_counts(db, [p.id for p in promos])
    return [
        PromotionUsageResponse(
            promotion_id=p.id,
            used=used.get(p.id, 0),
            usage_limit=p.usage_limit,
            exhausted=bool(p.usage_limit) and used.get(p.id, 0) >= p.usage_limit,
        )
        for p in promos
    ]


#: The register's view of counter promotions, mounted at `/pos/promotions` on
#: both the POS app and the main API.
pos_promotions_router = APIRouter()


@pos_promotions_router.get(
    "/available", response_model=list[AvailablePromotionResponse]
)
async def available_promotions(
    branch_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _: User = Depends(require("pos.register.access")),
):
    """Every counter promotion that runs at `branch_id`, auto and coupon, best
    first — with whether its schedule is live right now."""
    return [
        AvailablePromotionResponse(
            id=promo.id,
            name=promo.name,
            reward=promo.reward,
            reward_value=promo.reward_value,
            trigger_value=promo.trigger_value,
            category_ids=list(promo.category_ids or []),
            mode=mode,
            is_live_now=live,
            max_discount_amount=promo.max_discount_amount,
            employee_code_monthly_limit=promo.employee_code_monthly_limit,
        )
        for promo, mode, live in await auto_promotion_service.available_at(
            db, branch_id
        )
    ]


@pos_promotions_router.post("/employee-code", response_model=EmployeeCodeCheckResponse)
async def check_employee_code(
    data: EmployeeCodeCheckRequest,
    db: AsyncSession = Depends(get_db),
    user: User = Depends(require("pos.promotions.apply")),
):
    """Check a staff member's employee code for an employee coupon before the
    register selects it: 422, in words the cashier can read out, if the code
    is unknown, its owner is inactive, or this month's uses are spent.

    The register asks this whether it prices the check itself (local-first)
    or not; the code is checked again when the coupon is set
    (`PUT /pos/orders/{id}/coupon`) or the sale is synced, and on every
    re-price."""
    branch = await db.get(Branch, data.branch_id)
    # It answers with a colleague's name and allowance, so only for a branch
    # the caller works at — asked before anything about the promotion.
    if branch is not None:
        await assert_branch_access(db, user, branch.id)
    promotion = await db.get(Promotion, data.promotion_id)
    if promotion is None or branch is None:
        raise UnprocessableError("The employee discount does not run at this branch")
    checked = await employee_code_service.check(
        db, raw_code=data.code, promotion=promotion, branch=branch
    )
    return EmployeeCodeCheckResponse(
        code=checked.code,
        user_id=checked.user.id,
        name=checked.user.display_name or checked.code,
        used_this_month=checked.used_this_month,
        monthly_limit=checked.monthly_limit,
        remaining=checked.remaining,
    )


__all__ = [
    "pos_promotions_router",
    "promotion_usage_router",
    "promotions_router",
]
