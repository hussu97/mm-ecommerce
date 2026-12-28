"""
`POST /orders/{n}/refund` tells the customer, whether or not it was the whole order.

A partial used to stay quiet on purpose, so a customer who had been promised
money back heard nothing from the shop until their bank posted it.
"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.v1 import orders as orders_api
from app.models.order import OrderStatusEnum
from app.schemas.order import OrderRefundRequest
from app.services.providers.base import GatewayRefund


@pytest.mark.parametrize(
    "remaining,full,partial",
    [(Decimal("25.00"), 0, 1), (Decimal("0"), 1, 0)],
)
async def test_an_admin_refund_sends_exactly_one_email(
    monkeypatch, remaining, full, partial
):
    order = SimpleNamespace(
        source="online",
        payment_provider="stripe",
        status=OrderStatusEnum.DELIVERED,
        refunded_amount=Decimal("36.00"),
        admin_notes=None,
    )
    db = MagicMock()
    db.execute = AsyncMock(
        return_value=SimpleNamespace(scalar_one_or_none=lambda: order)
    )
    db.flush = AsyncMock()
    response = object()
    monkeypatch.setattr(
        orders_api.payment_service,
        "issue_admin_refund",
        AsyncMock(
            return_value=GatewayRefund(
                refund_id="re_1", amount=Decimal("26.00"), status="completed"
            )
        ),
    )
    monkeypatch.setattr(
        orders_api.payment_service, "refundable_amount", lambda _: remaining
    )
    monkeypatch.setattr(
        orders_api.order_service, "to_response", AsyncMock(return_value=response)
    )
    monkeypatch.setattr(orders_api.audit_service, "log_action", AsyncMock())
    monkeypatch.setattr(orders_api, "OrderRefundResponse", SimpleNamespace)
    full_email, partial_email = AsyncMock(), AsyncMock()
    monkeypatch.setattr(
        orders_api.email_service, "send_refund_notification", full_email
    )
    monkeypatch.setattr(
        orders_api.email_service, "send_partial_refund_notification", partial_email
    )

    await orders_api.refund_order_admin(
        request=MagicMock(),
        order_number="MM-1",
        data=OrderRefundRequest(amount=Decimal("26.00")),
        db=db,
        admin=SimpleNamespace(id="admin", email="a@example.com"),
    )

    assert full_email.await_count == full
    assert partial_email.await_count == partial
    if partial:
        # This refund's own amount, not the AED 36.00 sent back so far.
        partial_email.assert_awaited_once_with(response, amount=Decimal("26.00"))
