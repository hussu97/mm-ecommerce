"""
The dispatcher's question to the map, against a real database.

`courier_service._zone_couriers` is what lets a noon Send refusal reach Slider
before Lalamove (MM-20261229-001). The routing tests stub its answer; this is the
query itself, and that the quotes behind the choice survive a round trip.
"""

from __future__ import annotations

import os
import uuid
from decimal import Decimal

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.models.branch import Branch
from app.models.delivery_polygon import DeliveryPolygon, DeliveryPolygonVersion
from app.models.order import Order
from app.models.order_delivery import OrderDelivery
from app.models.polygon_branch_fulfilment import PolygonBranchFulfilment
from app.services.couriers import courier_service, lalamove_service
from app.services.couriers.lalamove_service import Estimate

DATABASE_URL = os.environ.get("TEST_DATABASE_URL") or os.environ.get("DATABASE_URL")

pytestmark = [
    pytest.mark.skipif(
        not DATABASE_URL, reason="needs a database — set TEST_DATABASE_URL"
    ),
    pytest.mark.asyncio,
]


@pytest.fixture
async def db():
    engine = create_async_engine(DATABASE_URL)
    async with engine.connect() as conn:
        trans = await conn.begin()
        session = AsyncSession(bind=conn, expire_on_commit=False)
        try:
            yield session
        finally:
            await session.close()
            await trans.rollback()
    await engine.dispose()


async def _branch(db) -> uuid.UUID:
    tag = uuid.uuid4().hex[:10]
    branch = Branch(name=f"pytest-zone {tag}", reference=f"ZC{tag}")
    db.add(branch)
    await db.flush()
    return branch.id


async def _al_khan(db, sharjah, barsha) -> uuid.UUID:
    """Production's row: Sharjah on a bike or noon, Barsha by car only."""
    version = DeliveryPolygonVersion(name="pytest-zone", is_active=False)
    db.add(version)
    await db.flush()
    polygon = DeliveryPolygon(
        version_id=version.id,
        name="Sharjah · Al Khan",
        delivery_fee=Decimal("0.00"),
        geometry={"type": "Polygon", "coordinates": []},
        min_lat=Decimal("25"),
        max_lat=Decimal("26"),
        min_lng=Decimal("55"),
        max_lng=Decimal("56"),
    )
    db.add(polygon)
    await db.flush()
    for rank, branch_id, provider, alternates in (
        (1, sharjah, "slider_bike", ["noon_send", "lalamove"]),
        (2, barsha, "slider_car", ["lalamove"]),
    ):
        db.add(
            PolygonBranchFulfilment(
                polygon_id=polygon.id,
                branch_id=branch_id,
                rank=rank,
                fulfilment_provider=provider,
                alternate_providers=alternates,
            )
        )
    await db.flush()
    return polygon.id


async def _ask(db, polygon_id, branch_id, original_provider=None):
    return await courier_service._zone_couriers(
        db,
        Order(branch_id=branch_id),
        OrderDelivery(
            provider="noon_send",
            polygon_id=polygon_id,
            original_provider=original_provider,
        ),
    )


async def test_the_answer_is_the_making_kitchens_own(db):
    sharjah, barsha, stranger = [await _branch(db) for _ in range(3)]
    polygon_id = await _al_khan(db, sharjah, barsha)

    ours = await _ask(db, polygon_id, sharjah)
    assert (ours.provider, ours.compares_pair) == ("slider_bike", True)

    # Same zone, other kitchen: too far for a bike, so there is no pair.
    theirs = await _ask(db, polygon_id, barsha)
    assert (theirs.provider, theirs.compares_pair) == ("slider_car", False)

    for polygon, branch in (
        (polygon_id, stranger),
        (None, sharjah),
        (polygon_id, None),
    ):
        nobody = await _ask(db, polygon, branch)
        assert (nobody.provider, nobody.compares_pair) == (None, False)


async def test_an_order_moved_by_hand_reports_no_pair(db):
    sharjah, barsha = await _branch(db), await _branch(db)
    polygon_id = await _al_khan(db, sharjah, barsha)
    moved = await _ask(db, polygon_id, sharjah, original_provider="slider_bike")
    assert (moved.provider, moved.compares_pair) == ("slider_bike", False)


async def test_both_quotes_are_written_to_the_delivery_row(db):
    order = Order(
        order_number=f"T-{uuid.uuid4().hex[:12]}",
        email="zone@example.com",
        branch_id=await _branch(db),
        order_type="delivery",
        source="online",
        delivery_method="delivery",
        delivery_fee=Decimal("0"),
        subtotal=Decimal("75"),
        total=Decimal("75"),
    )
    db.add(order)
    await db.flush()
    comparison = {
        "noon_send": {"cost": "13.50"},
        "slider_bike": {"cost": "15.65"},
    }
    delivery = await lalamove_service.record_order_delivery(
        db,
        order,
        zone=None,
        cart=None,
        provider="noon_send",
        estimate=Estimate(
            cost=Decimal("13.50"),
            currency="AED",
            distance_m=2108,
            quotation_id=None,
            comparison=comparison,
        ),
    )
    await db.refresh(delivery)
    assert delivery.quote_comparison == comparison
