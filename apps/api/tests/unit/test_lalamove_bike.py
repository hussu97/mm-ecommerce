"""
Booking Lalamove's bike, on the wire.

Which orders ask for one is `test_courier_routing`'s business. This is what is
sent when they do, and that a bike Lalamove will not quote never strands an
order that has nobody else left to carry it.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest

from app.models.order import Order, OrderStatusEnum
from app.models.order_delivery import OrderDelivery
from app.services.couriers import lalamove_service
from app.services.providers import lalamove_provider

BIKE = lalamove_service.BIKE_SERVICE_TYPE


class _Lalamove:
    """Lalamove's API: quotes the vehicles it has, books what was quoted."""

    def __init__(self, *, refuses=(), booking_status=201):
        self.refuses = refuses
        self.booking_status = booking_status
        self.quoted: list[str] = []
        self.booked: list[str] = []

    def __call__(self, **_kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def request(self, method, url, *, content=None, headers=None, **_kwargs):
        data = json.loads(content)["data"]
        if url.endswith("/v3/quotations"):
            vehicle = data["serviceType"]
            self.quoted.append(vehicle)
            if vehicle in self.refuses:
                return self._reply(422, {"errors": [{"id": "ERR_INVALID_FIELD"}]})
            total = "19" if vehicle == BIKE else "22"
            return self._reply(
                201,
                {
                    "data": {
                        "quotationId": f"Q-{vehicle}",
                        "priceBreakdown": {"total": total, "currency": "AED"},
                        "distance": {"value": "6800", "unit": "m"},
                        "stops": [{"stopId": "1"}, {"stopId": "2"}],
                    }
                },
            )
        self.booked.append(data["quotationId"])
        if self.booking_status != 201:
            return self._reply(
                self.booking_status, {"errors": [{"id": "ERR_INSUFFICIENT_CREDIT"}]}
            )
        total = "19" if data["quotationId"] == f"Q-{BIKE}" else "22"
        return self._reply(
            201,
            {
                "data": {
                    "orderId": "3661286875152491447",
                    "status": "ASSIGNING_DRIVER",
                    "priceBreakdown": {"total": total, "currency": "AED"},
                }
            },
        )

    @staticmethod
    def _reply(status, payload):
        return httpx.Response(
            status,
            json=payload,
            request=httpx.Request("POST", "https://rest.lalamove.com"),
        )


class _Db:
    def __init__(self, delivery):
        self.delivery = delivery

    async def commit(self):
        pass


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(lalamove_provider.settings, "LALAMOVE_API_KEY", "pk_test_x")
    monkeypatch.setattr(lalamove_provider.settings, "LALAMOVE_API_SECRET", "sk_test_x")
    monkeypatch.setattr(lalamove_provider.settings, "LALAMOVE_SERVICE_TYPE", "CAR")

    async def get_delivery(db, _order_id):
        return db.delivery

    async def pickup(_db, _branch_id=None):
        return lalamove_service.PickupPoint(
            name="Sharjah Kitchen",
            phone="+971600500500",
            address="Sharjah",
            latitude=25.3304,
            longitude=55.3736,
        )

    async def reference(_db, _delivery):
        return "4280596"

    async def nothing(*_args, **_kwargs):
        return None

    monkeypatch.setattr(lalamove_service, "get_delivery", get_delivery)
    monkeypatch.setattr(lalamove_service, "resolve_pickup", pickup)
    monkeypatch.setattr(lalamove_service.courier_reference, "assign", reference)
    monkeypatch.setattr(
        lalamove_service,
        "driver_assignment",
        SimpleNamespace(
            clear=nothing,
            record=nothing,
            Driver=SimpleNamespace(from_lalamove=lambda *_a, **_k: None),
        ),
    )


async def _book(monkeypatch, api, service_type):
    monkeypatch.setattr(lalamove_provider.httpx, "AsyncClient", api)
    delivery = OrderDelivery(order_id=uuid.uuid4(), provider="lalamove")
    order = Order(
        id=uuid.uuid4(),
        order_number="MM-20261229-001",
        status=OrderStatusEnum.PACKED,
        branch_id=uuid.uuid4(),
        shipping_address_snapshot={
            "latitude": 25.3235,
            "longitude": 55.3618,
            "phone": "+971501234567",
            "first_name": "A",
            "address_line_1": "Al Khan",
        },
    )
    return await lalamove_service.dispatch_order(
        _Db(delivery), order, service_type=service_type
    )


@pytest.mark.asyncio
async def test_a_bike_is_quoted_booked_and_recorded(monkeypatch):
    api = _Lalamove()
    delivery = await _book(monkeypatch, api, BIKE)
    assert api.quoted == ["MOTORCYCLE"]
    assert api.booked == ["Q-MOTORCYCLE"]
    assert delivery.cost_total == Decimal("19")
    assert delivery.price_breakdown["vehicle"] == "bike"
    assert delivery.last_error is None


@pytest.mark.asyncio
async def test_without_a_preference_it_is_a_car_as_before(monkeypatch):
    api = _Lalamove()
    delivery = await _book(monkeypatch, api, None)
    assert api.quoted == ["CAR"]
    assert delivery.price_breakdown["vehicle"] == "car"


@pytest.mark.asyncio
async def test_no_bike_to_quote_becomes_a_car_not_a_stranded_order(monkeypatch):
    api = _Lalamove(refuses={BIKE})
    delivery = await _book(monkeypatch, api, BIKE)
    assert api.quoted == ["MOTORCYCLE", "CAR"]
    assert api.booked == ["Q-CAR"]
    assert delivery.courier_order_id == "3661286875152491447"
    assert delivery.cost_total == Decimal("22")
    assert delivery.price_breakdown["vehicle"] == "car"


@pytest.mark.asyncio
async def test_neither_vehicle_quoting_is_one_ordinary_failure(monkeypatch):
    api = _Lalamove(refuses={BIKE, "CAR"})
    delivery = await _book(monkeypatch, api, BIKE)
    assert api.quoted == ["MOTORCYCLE", "CAR"]
    assert api.booked == []
    assert delivery.courier_order_id is None
    assert delivery.last_error


@pytest.mark.asyncio
async def test_a_failed_booking_is_never_followed_by_a_second_one(monkeypatch):
    """Only the quote is repeated. A create that failed may still have engaged
    somebody, so a car on top of it could be two drivers to one cake."""
    api = _Lalamove(booking_status=402)
    delivery = await _book(monkeypatch, api, BIKE)
    assert api.quoted == ["MOTORCYCLE"]
    assert api.booked == ["Q-MOTORCYCLE"]
    assert delivery.courier_order_id is None
    assert delivery.last_error


def test_a_webhook_price_keeps_the_vehicle_the_booking_wrote():
    delivery = OrderDelivery(order_id=uuid.uuid4(), provider="lalamove")
    lalamove_service.apply_price(delivery, {"total": "19"}, service_type=BIKE)
    lalamove_service.apply_price(delivery, {"total": "23", "priorityFee": "4"})
    assert delivery.cost_total == Decimal("23")
    assert delivery.price_breakdown == {
        "total": "23",
        "priorityFee": "4",
        "vehicle": "bike",
    }
