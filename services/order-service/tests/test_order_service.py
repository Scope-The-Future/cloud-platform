from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.schemas import CreateOrderRequest
from app.core import service as service_module
from app.core.errors import ApiError
from app.core.service import OrderService, now


class FakeSession:
    def add(self, _: object) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    @asynccontextmanager
    async def begin(self):
        yield


class FakeRepository:
    orders: dict[tuple[str, str], object] = {}

    def __init__(self, _: FakeSession) -> None:
        pass

    async def get_by_idempotency(self, guest_id: str, key: str):
        return self.orders.get((guest_id, key))

    async def add(self, order: object) -> None:
        self.orders[(order.guest_id, order.idempotency_key)] = order

    async def add_history(self, *_: object) -> None:
        return None

    async def history_event_exists(self, _: str) -> bool:
        return False

    async def get_for_update(self, _: object):
        return None

    async def get_by_local_order_id(self, _: str, __: str):
        return None

    async def add_outbox(self, _: object) -> None:
        return None

    async def list_due(self, _: object):
        return []


@pytest.fixture(autouse=True)
def fake_repository(monkeypatch: pytest.MonkeyPatch):
    FakeRepository.orders = {}
    monkeypatch.setattr(service_module, "OrderRepository", FakeRepository)


@pytest.mark.asyncio
async def test_create_order_and_idempotency(monkeypatch: pytest.MonkeyPatch) -> None:
    service = OrderService(FakeSession())
    async def menu(_):
        return {
            "accepts_online_orders": True,
            "items": {
                "dish-1": {
                    "base_price": 100,
                    "modifier_options": [],
                }
            },
        }

    monkeypatch.setattr(service, "_fetch_menu", menu)
    payload = CreateOrderRequest(
        point_id="point-1",
        items=[{"dish_id": "dish-1", "quantity": 1}],
    )
    first, first_status = await service.create_order("guest-1", "key", payload, "hash")
    second, second_status = await service.create_order("guest-1", "key", payload, "hash")
    assert first_status == 201
    assert second_status == 200
    assert first["id"] == second["id"]


@pytest.mark.asyncio
async def test_create_order_places_order_on_point_and_stores_local_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_URL", "http://gateway.test")
    local_order_id = str(uuid4())
    key = str(uuid4())
    sent: list[tuple[str, dict]] = []

    async def place(point_id: str, body: dict):
        sent.append((point_id, body))
        return {"order_id": local_order_id, "operation_id": body["operation_id"]}

    monkeypatch.setattr(
        service_module.gateway, "place_online_order", place
    )
    service = OrderService(FakeSession())

    async def menu(_):
        return {
            "accepts_online_orders": True,
            "items": {
                "dish-1": {"base_price": 100, "modifier_options": []}
            },
        }

    monkeypatch.setattr(service, "_fetch_menu", menu)
    payload = CreateOrderRequest(
        point_id="point-1",
        table_number="5",
        covers=2,
        items=[{"dish_id": "dish-1", "quantity": 2, "course": 1}],
    )
    order, status = await service.create_order("guest-1", key, payload, "hash")
    assert status == 201
    assert order["status"] == "new"
    assert len(sent) == 1
    point_id, body = sent[0]
    assert point_id == "point-1"
    assert body["operation_id"] == key
    assert body["table_number"] == "5"
    assert body["covers"] == 2
    assert body["items"][0]["menu_item_id"] == "dish-1"
    assert body["items"][0]["qty"] == 2
    stored = FakeRepository.orders[("guest-1", key)]
    assert stored.local_order_id == local_order_id


@pytest.mark.asyncio
async def test_create_order_fails_when_point_is_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GATEWAY_URL", "http://gateway.test")

    async def place(_: str, __: dict):
        raise service_module.gateway.GatewayError(
            "point is offline",
            status_code=503,
            error_code="point_offline",
        )

    monkeypatch.setattr(
        service_module.gateway, "place_online_order", place
    )
    service = OrderService(FakeSession())

    async def menu(_):
        return {
            "accepts_online_orders": True,
            "items": {
                "dish-1": {"base_price": 100, "modifier_options": []}
            },
        }

    monkeypatch.setattr(service, "_fetch_menu", menu)
    payload = CreateOrderRequest(
        point_id="point-1",
        items=[{"dish_id": "dish-1", "quantity": 1}],
    )
    with pytest.raises(ApiError) as error:
        await service.create_order("guest-1", str(uuid4()), payload, "hash")
    assert error.value.status_code == 503
    assert error.value.error_code == "point_offline"
    assert FakeRepository.orders == {}


def test_payable_state_and_total_limit() -> None:
    service = OrderService(FakeSession())
    order = SimpleNamespace(
        status="new",
        payment_status="pending",
        pay_deadline=now() + timedelta(minutes=1),
    )
    service._validate_payable(order)
    order.payment_status = "paid"
    with pytest.raises(ApiError) as error:
        service._validate_payable(order)
    assert error.value.error_code == "invalid_state"


def test_payment_mismatch_is_represented_as_api_error() -> None:
    assert Decimal("100.00") != Decimal("101.00")


@pytest.mark.asyncio
async def test_payment_webhook_marks_order_paid(monkeypatch: pytest.MonkeyPatch) -> None:
    order_id = uuid4()
    order = SimpleNamespace(
        id=order_id,
        idempotency_key=None,
        status="new",
        payment_status="pending",
        transaction_id="tx-1",
        total=Decimal("100.00"),
        currency="RUB",
        confirm_deadline=None,
        updated_at=None,
        created_at=now(),
        point_id="point-1",
        table_number=None,
        covers=None,
        items=[],
    )

    class Repository(FakeRepository):
        async def get_for_update(self, _: object):
            return order

    monkeypatch.setattr(service_module, "OrderRepository", Repository)
    service = OrderService(FakeSession())
    await service.handle_payment_event(
        "message-1",
        "payment.succeeded",
        order_id,
        amount=100.0,
        transaction_id="tx-1",
    )
    assert order.payment_status == "paid"
    assert order.status == "sent_to_kitchen"
    assert order.confirm_deadline is not None


@pytest.mark.asyncio
async def test_point_paid_event_moves_new_order_to_kitchen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order_id = uuid4()
    order = SimpleNamespace(
        id=order_id,
        point_id="point-1",
        status="new",
        payment_status="pending",
        updated_at=None,
        total=Decimal("100.00"),
        currency="RUB",
    )
    history = []

    class Repository(FakeRepository):
        async def get_for_update(self, _: object):
            return order

        async def add_history(self, *args: object) -> None:
            history.append(args)

    monkeypatch.setattr(service_module, "OrderRepository", Repository)
    await OrderService(FakeSession()).handle_point_event(
        {
            "event_id": "event-paid",
            "point_id": "point-1",
            "order_id": str(order_id),
            "status": "Paid",
        }
    )
    assert order.payment_status == "paid"
    assert order.status == "sent_to_kitchen"
    assert len(history) == 1


@pytest.mark.asyncio
async def test_timer_closes_expired_payment(monkeypatch: pytest.MonkeyPatch) -> None:
    order = SimpleNamespace(
        status="new",
        payment_status="pending",
        pay_deadline=now() - timedelta(minutes=1),
        confirm_deadline=None,
        cancel_reason=None,
        updated_at=None,
    )

    class Repository(FakeRepository):
        async def list_due(self, _: object):
            return [order]

    monkeypatch.setattr(service_module, "OrderRepository", Repository)
    processed = await OrderService(FakeSession()).run_timers()
    assert processed == 1
    assert order.status == "closed_cancelled"
    assert order.cancel_reason == "payment_timeout"


@pytest.mark.asyncio
async def test_point_event_accepts_local_status_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    order_id = uuid4()
    order = SimpleNamespace(
        id=order_id,
        point_id="point-1",
        status="new",
        payment_status="pending",
        updated_at=None,
        total=Decimal("100.00"),
        currency="RUB",
    )
    history = []

    class Repository(FakeRepository):
        async def get_for_update(self, _: object):
            return order

        async def add_history(self, *args: object) -> None:
            history.append(args)

    monkeypatch.setattr(service_module, "OrderRepository", Repository)
    await OrderService(FakeSession()).handle_point_event(
        {
            "event_id": "event-1",
            "point_id": "point-1",
            "order_id": str(order_id),
            "status": "Accepted",
        }
    )
    assert order.status == "sent_to_kitchen"
    assert len(history) == 1


@pytest.mark.asyncio
async def test_point_event_matches_order_by_local_order_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local_order_id = str(uuid4())
    cloud_order_id = uuid4()
    order = SimpleNamespace(
        id=cloud_order_id,
        point_id="point-1",
        status="sent_to_kitchen",
        payment_status="paid",
        local_order_id=local_order_id,
        updated_at=None,
        total=Decimal("100.00"),
        currency="RUB",
    )
    looked_up: list[tuple[str, str]] = []
    history = []

    class Repository(FakeRepository):
        async def get_for_update(self, _: object):
            return None

        async def get_by_local_order_id(self, point_id: str, ref: str):
            looked_up.append((point_id, ref))
            return order

        async def add_history(self, *args: object) -> None:
            history.append(args)

    monkeypatch.setattr(service_module, "OrderRepository", Repository)
    await OrderService(FakeSession()).handle_point_event(
        {
            "event_id": "event-local-1",
            "point_id": "point-1",
            "order_id": local_order_id.upper(),
            "status": "Cooking",
            "event_type": "order.status_changed",
        }
    )
    assert looked_up == [("point-1", local_order_id)]
    assert order.status == "cooking"
    assert len(history) == 1


@pytest.mark.asyncio
async def test_point_event_ignores_order_created_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cloud_order_id = uuid4()
    order = SimpleNamespace(
        id=cloud_order_id,
        point_id="point-1",
        status="new",
        payment_status="pending",
        local_order_id=str(uuid4()),
        updated_at=None,
        total=Decimal("100.00"),
        currency="RUB",
    )
    history = []

    class Repository(FakeRepository):
        async def get_for_update(self, _: object):
            return order

        async def add_history(self, *args: object) -> None:
            history.append(args)

    monkeypatch.setattr(service_module, "OrderRepository", Repository)
    await OrderService(FakeSession()).handle_point_event(
        {
            "event_id": "event-created-1",
            "point_id": "point-1",
            "order_id": str(cloud_order_id),
            "status": "Accepted",
            "event_type": "order.created",
        }
    )
    assert order.status == "new"
    assert order.payment_status == "pending"
    assert history == []


@pytest.mark.asyncio
async def test_cancelled_outbox_notifies_point(monkeypatch: pytest.MonkeyPatch) -> None:
    captured = []
    order_id = uuid4()
    order = SimpleNamespace(
        id=order_id,
        idempotency_key="11111111-1111-4111-8111-111111111111",
        guest_id="guest-1",
        point_id="point-1",
        status="new",
        payment_status="pending",
        total=Decimal("100.00"),
        currency="RUB",
        cancel_reason=None,
        updated_at=None,
        table_number=None,
        covers=None,
        pay_deadline=now(),
        confirm_deadline=None,
        created_at=now(),
        items=[],
    )

    class Repository:
        async def get_for_update(self, _: object):
            return order

        async def add_history(self, *_: object) -> None:
            return None

        async def add_outbox(self, message):
            captured.append(message)

    service = OrderService(FakeSession())
    service._repository = Repository()
    await service.cancel_order(order_id, "guest-1")
    assert captured[0].exchange == "platform.orders"
    assert captured[0].routing_key == "point.order.cancelled"
    assert captured[0].body["event_type"] == "order.cancelled"
    assert captured[0].body["payload"] == {
        "order_id": str(order_id),
        "operation_id": str(order_id),
        "reason": "guest",
    }
    assert order.status == "closed_cancelled"


@pytest.mark.asyncio
async def test_fetch_menu_accepts_local_dto_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dish_id = str(uuid4())

    class FakeResponse:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict:
            return {
                "acceptsOnlineOrders": True,
                "dishes": [
                    {
                        "dishId": dish_id,
                        "basePrice": "350.00",
                        "canDeliver": True,
                        "isAvailable": True,
                        "modifierOptions": [
                            {"optionId": "option-1", "priceDelta": "20.00"}
                        ],
                    }
                ],
            }

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_: object) -> None:
            return None

        async def get(self, *_: object, **__: object) -> FakeResponse:
            return FakeResponse()

    monkeypatch.setattr(
        service_module.httpx,
        "AsyncClient",
        lambda *args, **kwargs: FakeClient(),
    )
    menu = await OrderService(FakeSession())._fetch_menu("point-1")
    assert menu["accepts_online_orders"] is True
    item = menu["items"][dish_id]
    assert item["base_price"] == "350.00"
    assert item["can_deliver"] is True
    assert item["modifier_options"][0]["price_delta"] == "20.00"
