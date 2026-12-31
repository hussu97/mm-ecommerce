"""The website loyalty programme: what it offers, where a shopper stands, and
the terms the console edits."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import cache_get, cache_set
from app.core.deps import get_db, get_db_lazy, get_optional_user
from app.core.exceptions import NotFoundError
from app.core.limiter import limiter
from app.core.permissions import require
from app.models.user import User
from app.schemas.loyalty import (
    LoyaltyProgramResponse,
    LoyaltySettingsResponse,
    LoyaltySettingsUpdate,
    LoyaltyStatus,
    LoyaltyStatusRequest,
)
from app.services import audit_service, storefront_cache
from app.services.orders import loyalty_service

router = APIRouter()

#: Retired by `storefront_cache` on every write to the settings row.
_PROGRAM_KEY = "loyalty:program"
_PROGRAM_TTL = 300


@router.get("/program", response_model=LoyaltyProgramResponse | None)
@limiter.limit("60/minute")
async def loyalty_program(request: Request, db: AsyncSession = Depends(get_db_lazy)):
    """The programme as advertised, or `null` while none is running."""
    cached = await cache_get(_PROGRAM_KEY)
    if cached is not None:
        return cached["program"]
    program = await loyalty_service.program(db)
    await cache_set(
        _PROGRAM_KEY,
        {"program": program.model_dump(mode="json") if program else None},
        ttl=await storefront_cache.seconds_to_next_promo_boundary(db, _PROGRAM_TTL),
    )
    return program


@router.post("/status", response_model=LoyaltyStatus | None)
@limiter.limit("60/minute")
async def loyalty_status(
    request: Request,
    data: LoyaltyStatusRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User | None = Depends(get_optional_user),
):
    """
    Where this shopper would stand if they placed the basket now, or `null`
    when we do not know who they are.

    A POST so the phone number stays out of URLs and access logs. Open to
    guests, who are most of the shop's customers, and rate limited because it
    answers a question about whichever number it is given.
    """
    phone = await loyalty_service.known_phone(
        db,
        given=data.phone,
        user_id=current_user.id if current_user else None,
        own=current_user.phone if current_user else None,
    )
    quote = await loyalty_service.quote(
        db,
        phone=phone,
        subtotal=data.order_subtotal,
        promo_applied=data.promo_applied,
    )
    return quote.status


@router.get("/settings", response_model=LoyaltySettingsResponse)
async def read_loyalty_settings(
    db: AsyncSession = Depends(get_db),
    _admin: User = Depends(require("marketing.manage")),
):
    settings = await loyalty_service.get_settings(db)
    if settings is None:
        raise NotFoundError("Loyalty settings are missing")
    return settings


@router.put("/settings", response_model=LoyaltySettingsResponse)
async def update_loyalty_settings(
    request: Request,
    data: LoyaltySettingsUpdate,
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require("marketing.manage")),
):
    """Change the terms. The storefront follows within seconds."""
    settings = await loyalty_service.get_settings(db)
    if settings is None:
        raise NotFoundError("Loyalty settings are missing")
    changes = data.model_dump(exclude_unset=True, exclude_none=True)
    for field, value in changes.items():
        setattr(settings, field, value)
    await db.flush()
    await db.refresh(settings)
    await audit_service.log_action(
        db,
        action="UPDATE",
        entity_type="loyalty_settings",
        entity_id=str(settings.id),
        entity_label="Loyalty programme",
        admin=admin,
        changes={"data": data.model_dump(mode="json", exclude_unset=True)},
        request=request,
    )
    return settings
