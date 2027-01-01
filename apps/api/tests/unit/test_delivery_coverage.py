"""
The fees the storefront publishes come off the active map.

The FAQ, the structured data and the `llms*.txt` files each held a typed copy,
and after the map was redrawn they went on saying "free anywhere in Sharjah"
while the checkout charged AED 10.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, patch

from app.services.delivery import delivery_service
from app.services.delivery.delivery_zone_service import Zone


def _zone(name, fee, threshold, provider="slider_car", **overrides):
    return Zone(
        id=uuid.uuid4(),
        name=name,
        delivery_fee=Decimal(fee),
        fulfilment_provider=provider,
        min_lat=24.0,
        max_lat=26.0,
        min_lng=54.0,
        max_lng=57.0,
        rings=(),
        **{
            "free_delivery_eligible": True,
            "free_delivery_threshold": Decimal(threshold),
            **overrides,
        },
    )


async def _coverage(*zones):
    with patch.object(
        delivery_service.delivery_zone_service,
        "get_active_zones",
        new=AsyncMock(return_value=zones),
    ):
        return await delivery_service.coverage(AsyncMock())


async def test_bands_are_by_emirate_and_speed_cheapest_same_day_first():
    bands = await _coverage(
        _zone("Abu Dhabi · Yas Island", "80", "200", "third_party"),
        _zone("Dubai · Downtown Dubai", "15", "75"),
        _zone("Dubai · Lehbab", "20", "150"),
        _zone("Dubai · Hatta", "80", "200", "third_party"),
        _zone("Ajman · Al Jurf", "10", "75"),
    )

    assert [(b.emirate, b.speed) for b in bands] == [
        ("Ajman", "express"),
        ("Dubai", "express"),
        ("Abu Dhabi", "next_day"),
        ("Dubai", "next_day"),
    ]
    dubai = bands[1]
    assert (dubai.fee_min, dubai.fee_max) == (15, 20)
    assert (dubai.free_from_min, dubai.free_from_max) == (75, 150)


async def test_no_band_names_a_zone():
    """Zone names are operational; only the emirate reaches a customer."""
    (band,) = await _coverage(_zone("Sharjah · Al Majaz", "10", "50"))
    assert "Majaz" not in band.model_dump_json()


async def test_a_free_zone_does_not_drag_the_threshold_to_zero():
    """One free area beside areas that charge is "AED 0-10, free from 50", not
    "free from 0"."""
    (band,) = await _coverage(
        _zone("Sharjah · Halwan", "0", "0"), _zone("Sharjah · Al Majaz", "10", "50")
    )
    assert (band.fee_min, band.fee_max) == (0, 10)
    assert (band.free_from_min, band.free_from_max) == (50, 50)


async def test_a_band_that_cannot_be_priced_publishes_no_figure():
    (band,) = await _coverage(
        _zone("Dubai · Downtown Dubai", "15", "75"),
        _zone("Dubai · Hatta", "0", "0", pricing_mode="dynamic"),
    )
    assert band.fee_min is None and band.fee_max is None
    assert band.free_from_min is None


async def test_a_zone_that_never_waives_its_fee_means_no_free_claim():
    (band,) = await _coverage(
        _zone("Dubai · Downtown Dubai", "15", "75"),
        _zone("Dubai · Lehbab", "20", "150", free_delivery_eligible=False),
    )
    assert band.fee_max == 20
    assert band.free_from_min is None and band.free_from_max is None
