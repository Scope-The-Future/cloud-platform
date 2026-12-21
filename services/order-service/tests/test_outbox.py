from __future__ import annotations

from types import SimpleNamespace
from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.service import OrderService


@pytest.mark.asyncio
async def test_paid_outbox_uses_events_exchange(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = []
    service = OrderService(SimpleNamespace())

    class Repository:
        async def add_outbox(self, message):
            captured.append(message)

    service._repository = Repository()
    order = SimpleNamespace(
        id=uuid4(),
        idempotency_key=str(uuid4()),
        point_id="point-1",
        created_at=None,
        total=Decimal("100.00"),
        payment_status="paid",
        table_number="12",
        covers=2,
        items=[],
    )
    await service._add_paid_outbox(order)
    assert captured[0].exchange == "platform.orders"
    assert captured[0].routing_key == "point.order.paid"
    assert captured[0].body["event_type"] == "order.paid"
    assert captured[0].body["payload"]["operation_id"] == order.idempotency_key


@pytest.mark.asyncio
async def test_paid_outbox_omits_non_uuid_operation_id() -> None:
    captured = []
    service = OrderService(SimpleNamespace())

    class Repository:
        async def add_outbox(self, message):
            captured.append(message)

    service._repository = Repository()
    order = SimpleNamespace(
        id=uuid4(),
        idempotency_key="web-session-key",
        point_id="point-1",
        created_at=None,
        total=Decimal("100.00"),
        payment_status="paid",
        table_number="12",
        covers=2,
        items=[],
    )

    await service._add_paid_outbox(order)

    assert captured[0].body["payload"]["operation_id"] is None
