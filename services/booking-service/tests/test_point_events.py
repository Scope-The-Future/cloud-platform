from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import httpx
import pytest

from app.core.errors import ApiError
from app.core.service import BookingService, now
from app.infrastructure import gateway
from app.infrastructure.gateway import (
    GatewayClient,
    GatewayError,
    point_reservation_id,
)
from app.infrastructure.point_events import PointEventConsumer, parse_point_event
from tests.test_booking_service import (
    FakeRepository,
    FakeSession,
    make_table,
    seed_reservation,
    table_id,
)


class FakeMessage:
    def __init__(
        self,
        routing_key: str,
        body: dict[str, Any],
        *,
        headers: dict[str, Any] | None = None,
        message_id: str = "event-1",
    ) -> None:
        self.routing_key = routing_key
        self.body = (
            body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
        )
        self.headers = headers if headers is not None else {"point_id": "point-1"}
        self.message_id = message_id
        self.acked = False
        self.rejected = False
        self.requeue: bool | None = None

    async def ack(self) -> None:
        self.acked = True

    async def reject(self, requeue: bool = False) -> None:
        self.rejected = True
        self.requeue = requeue


class FakeGatewayClient:
    enabled = True

    def __init__(self) -> None:
        self.placed: list[dict[str, Any]] = []
        self.cancelled: list[dict[str, Any]] = []
        self.place_error: Exception | None = None
        self.place_payload: dict[str, Any] = {"reservation_id": "point-res-1"}

    async def place_reservation(self, point_id: str, **kwargs: Any) -> dict[str, Any]:
        self.placed.append({"point_id": point_id, **kwargs})
        if self.place_error is not None:
            raise self.place_error
        return self.place_payload

    async def cancel_reservation(
        self, point_id: str, reservation_id: str, *, reason: str = ""
    ) -> dict[str, Any]:
        self.cancelled.append(
            {
                "point_id": point_id,
                "reservation_id": reservation_id,
                "reason": reason,
            }
        )
        return {"reservation_id": reservation_id, "status": "Cancelled"}


@pytest.fixture(autouse=True)
def fake_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.core import service as service_module

    FakeRepository.tables = {}
    FakeRepository.reservations = {}
    monkeypatch.setattr(service_module, "BookingRepository", FakeRepository)


@pytest.fixture
def service() -> BookingService:
    FakeRepository.tables = {
        "point-1": {
            "1": make_table("1", 2),
            "2": make_table("2", 4),
        }
    }
    FakeRepository.reservations = {}
    return BookingService(FakeSession())


@pytest.fixture
def fake_gateway(monkeypatch: pytest.MonkeyPatch) -> FakeGatewayClient:
    client = FakeGatewayClient()
    monkeypatch.setattr(gateway, "get_gateway_client", lambda: client)
    return client


# ----------------- parsing / consumer -----------------


def test_parse_point_event_extracts_headers_and_body() -> None:
    message = FakeMessage(
        "point.reservation.status_changed",
        {
            "reservation_id": "point-res-1",
            "table_number": "1",
            "old_status": "confirmed",
            "new_status": "seated",
            "reason": "",
            "at": "2026-12-20T18:00:00+00:00",
        },
        headers={
            "point_id": "point-1",
            "occurred_at": "2026-12-20T18:00:00+00:00",
        },
    )
    event = parse_point_event(message)  # type: ignore[arg-type]
    assert event["point_id"] == "point-1"
    assert event["event_type"] == "reservation.status_changed"
    assert event["occurred_at"] == "2026-12-20T18:00:00+00:00"
    assert event["event_id"] == "event-1"
    assert event["reservation_id"] == "point-res-1"
    assert event["new_status"] == "seated"


def test_parse_point_event_requires_point_id_header() -> None:
    message = FakeMessage(
        "point.reservation.status_changed",
        {"reservation_id": "r", "new_status": "seated"},
        headers={},
    )
    with pytest.raises(ValueError):
        parse_point_event(message)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_consumer_dispatches_and_acks() -> None:
    handled: list[dict[str, Any]] = []

    async def handler(event: dict[str, Any]) -> None:
        handled.append(event)

    consumer = PointEventConsumer("amqp://unused", handler)
    message = FakeMessage(
        "point.reservation.status_changed",
        {"reservation_id": "point-res-1", "new_status": "seated"},
    )
    await consumer._on_message(message)  # type: ignore[arg-type]
    assert message.acked is True
    assert message.rejected is False
    assert handled[0]["new_status"] == "seated"


@pytest.mark.asyncio
async def test_consumer_rejects_malformed_without_requeue() -> None:
    async def handler(event: dict[str, Any]) -> None:  # pragma: no cover
        raise AssertionError("must not be called")

    consumer = PointEventConsumer("amqp://unused", handler)
    message = FakeMessage(
        "point.reservation.status_changed",
        b"not-json",  # type: ignore[arg-type]
    )
    await consumer._on_message(message)  # type: ignore[arg-type]
    assert message.rejected is True
    assert message.requeue is False
    assert message.acked is False


@pytest.mark.asyncio
async def test_consumer_rejects_when_handler_fails() -> None:
    async def handler(event: dict[str, Any]) -> None:
        raise RuntimeError("database is down")

    consumer = PointEventConsumer("amqp://unused", handler)
    message = FakeMessage(
        "point.reservation.status_changed",
        {"reservation_id": "point-res-1", "new_status": "seated"},
    )
    await consumer._on_message(message)  # type: ignore[arg-type]
    assert message.rejected is True
    assert message.requeue is False


# ----------------- point -> cloud status sync -----------------


@pytest.mark.asyncio
async def test_apply_point_reservation_status_updates_tracked_reservation(
    service: BookingService,
) -> None:
    reservation = seed_reservation(
        table_id(service, "1"), now() + timedelta(hours=1)
    )
    reservation.point_reservation_id = "point-res-1"
    at = now()
    applied = await service.apply_point_reservation_status(
        point_id="point-1",
        point_reservation_id="point-res-1",
        status="seated",
        old_status="confirmed",
        occurred_at=at,
    )
    assert applied is True
    assert reservation.status == "seated"
    assert reservation.ended_at is None

    completed = now()
    applied = await service.apply_point_reservation_status(
        point_id="point-1",
        point_reservation_id="point-res-1",
        status="Completed",  # local app enum name
        occurred_at=completed,
    )
    assert applied is True
    assert reservation.status == "completed"
    assert reservation.ended_at == completed


@pytest.mark.asyncio
async def test_apply_point_reservation_status_records_cancel_reason(
    service: BookingService,
) -> None:
    reservation = seed_reservation(
        table_id(service, "1"), now() + timedelta(hours=1)
    )
    reservation.point_reservation_id = "point-res-1"
    applied = await service.apply_point_reservation_status(
        point_id="point-1",
        point_reservation_id="point-res-1",
        status="cancelled",
        old_status="confirmed",
        reason="планы изменились",
    )
    assert applied is True
    assert reservation.status == "cancelled"
    assert reservation.cancel_reason == "планы изменились"
    assert reservation.ended_at is not None


@pytest.mark.asyncio
async def test_apply_point_reservation_status_is_idempotent(
    service: BookingService,
) -> None:
    reservation = seed_reservation(
        table_id(service, "1"),
        now() + timedelta(hours=1),
        status="seated",
    )
    reservation.point_reservation_id = "point-res-1"
    applied = await service.apply_point_reservation_status(
        point_id="point-1",
        point_reservation_id="point-res-1",
        status="seated",
    )
    assert applied is True
    assert reservation.status == "seated"


@pytest.mark.asyncio
async def test_apply_point_reservation_status_ignores_untracked_reservation(
    service: BookingService,
) -> None:
    applied = await service.apply_point_reservation_status(
        point_id="point-1",
        point_reservation_id="unknown-reservation",
        status="seated",
    )
    assert applied is False


@pytest.mark.asyncio
async def test_apply_point_reservation_status_rejects_unknown_status(
    service: BookingService,
) -> None:
    with pytest.raises(ApiError) as error:
        await service.apply_point_reservation_status(
            point_id="point-1",
            point_reservation_id="point-res-1",
            status="flying",
        )
    assert error.value.status_code == 400
    assert error.value.error_code == "invalid_status"


@pytest.mark.asyncio
async def test_handle_point_event_applies_reservation_status(
    service: BookingService, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import point_events

    reservation = seed_reservation(
        table_id(service, "1"), now() + timedelta(hours=1)
    )
    reservation.point_reservation_id = "point-res-1"

    class FakeSessionContext:
        async def __aenter__(self) -> FakeSession:
            return FakeSession()

        async def __aexit__(self, *exc: object) -> bool:
            return False

    monkeypatch.setattr(point_events, "session_factory", FakeSessionContext)
    await point_events.handle_point_event(
        {
            "event_type": "reservation.status_changed",
            "point_id": "point-1",
            "reservation_id": "point-res-1",
            "old_status": "confirmed",
            "new_status": "no_show",
            "reason": "",
            "at": "2026-12-20T18:00:00+00:00",
        }
    )
    assert reservation.status == "no_show"
    assert reservation.ended_at is not None


@pytest.mark.asyncio
async def test_handle_point_event_ignores_unrelated_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core import point_events

    def fail_session() -> object:
        raise AssertionError("database must not be touched")

    monkeypatch.setattr(point_events, "session_factory", fail_session)
    await point_events.handle_point_event(
        {
            "event_type": "order.status_changed",
            "point_id": "point-1",
            "order_id": "order-1",
            "new_status": "ready",
        }
    )


# ----------------- cloud -> point via gateway -----------------


@pytest.mark.asyncio
async def test_create_reservation_pushes_to_point_and_stores_id(
    service: BookingService,
    fake_gateway: FakeGatewayClient,
) -> None:
    operation_id = uuid4()
    start = now() + timedelta(hours=2)
    result, status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=operation_id,
        starts_at=start,
        duration_minutes=90,
        guest_id="guest-1",
        guest_name="Иван",
        guest_count=2,
        phone="+79990000000",
        notes="у окна",
    )
    assert status == 201
    assert result["point_reservation_id"] == "point-res-1"
    assert len(fake_gateway.placed) == 1
    sent = fake_gateway.placed[0]
    assert sent["point_id"] == "point-1"
    assert sent["operation_id"] == str(operation_id)
    assert sent["table_number"] == "1"
    assert sent["duration_minutes"] == 90
    assert sent["guest_id"] == "guest-1"
    assert sent["guest_name"] == "Иван"
    assert sent["guest_count"] == 2
    assert sent["starts_at"].startswith(start.strftime("%Y-%m-%dT%H:%M:%S"))

    reservation = FakeRepository.reservations[next(iter(FakeRepository.reservations))]
    assert reservation.point_reservation_id == "point-res-1"

    applied = await service.apply_point_reservation_status(
        point_id="point-1",
        point_reservation_id="point-res-1",
        status="seated",
    )
    assert applied is True
    assert reservation.status == "seated"


@pytest.mark.asyncio
async def test_create_reservation_keeps_working_when_gateway_fails(
    service: BookingService,
    fake_gateway: FakeGatewayClient,
) -> None:
    fake_gateway.place_error = GatewayError("point offline", error_code="point_offline")
    result, status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=uuid4(),
        starts_at=now() + timedelta(hours=1),
        duration_minutes=60,
    )
    assert status == 201
    assert result["status"] == "confirmed"
    assert result["point_reservation_id"] is None


@pytest.mark.asyncio
async def test_create_reservation_skips_gateway_when_not_configured(
    service: BookingService,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class DisabledGateway(FakeGatewayClient):
        enabled = False

    client = DisabledGateway()
    monkeypatch.setattr(gateway, "get_gateway_client", lambda: client)
    result, status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=uuid4(),
        starts_at=now() + timedelta(hours=1),
        duration_minutes=60,
    )
    assert status == 201
    assert result["point_reservation_id"] is None
    assert client.placed == []


@pytest.mark.asyncio
async def test_cancel_reservation_notifies_point(
    service: BookingService,
    fake_gateway: FakeGatewayClient,
) -> None:
    reservation = seed_reservation(
        table_id(service, "1"), now() + timedelta(hours=1)
    )
    reservation.point_reservation_id = "point-res-1"
    result = await service.cancel_reservation(
        reservation.id, reason="гость передумал"
    )
    assert result["status"] == "cancelled"
    assert fake_gateway.cancelled == [
        {
            "point_id": "point-1",
            "reservation_id": "point-res-1",
            "reason": "гость передумал",
        }
    ]


@pytest.mark.asyncio
async def test_cancel_reservation_without_point_id_does_not_call_gateway(
    service: BookingService,
    fake_gateway: FakeGatewayClient,
) -> None:
    reservation = seed_reservation(
        table_id(service, "1"), now() + timedelta(hours=1)
    )
    result = await service.cancel_reservation(reservation.id)
    assert result["status"] == "cancelled"
    assert fake_gateway.cancelled == []


# ----------------- gateway HTTP client -----------------


def test_point_reservation_id_accepts_payload_spellings() -> None:
    assert point_reservation_id({"reservation_id": "a"}) == "a"
    assert point_reservation_id({"reservationId": "b"}) == "b"
    assert point_reservation_id({"ReservationId": "c"}) == "c"
    assert point_reservation_id({}) is None
    assert point_reservation_id(None) is None


@pytest.mark.asyncio
async def test_gateway_client_place_reservation_request() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"reservation_id": "point-res-1"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = GatewayClient("http://gateway-ws:8080/", "secret", http=http)
    payload = await client.place_reservation(
        "point-1",
        operation_id="op-1",
        table_number="5",
        starts_at="2026-12-20T18:00:00+00:00",
        duration_minutes=60,
        guest_id="guest-1",
        guest_count=2,
    )
    assert payload == {"reservation_id": "point-res-1"}
    request = captured[0]
    assert request.method == "POST"
    assert request.url.path == "/internal/v1/points/point-1/reservations"
    assert request.headers["X-Internal-Token"] == "secret"
    body = json.loads(request.content)
    assert body["operation_id"] == "op-1"
    assert body["table_number"] == "5"
    assert body["duration_minutes"] == 60
    assert body["guest_id"] == "guest-1"
    assert body["guest_count"] == 2
    assert "guest_name" not in body
    await client.aclose()


@pytest.mark.asyncio
async def test_gateway_client_cancel_reservation_request() -> None:
    captured: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"status": "Cancelled"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = GatewayClient("http://gateway-ws:8080", "secret", http=http)
    await client.cancel_reservation("point-1", "point-res-1", reason="no show")
    request = captured[0]
    assert request.method == "POST"
    assert (
        request.url.path
        == "/internal/v1/points/point-1/reservations/point-res-1/cancel"
    )
    assert json.loads(request.content) == {"reason": "no show"}
    await client.aclose()


@pytest.mark.asyncio
async def test_gateway_client_raises_with_error_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={"error_code": "point_offline", "message": "point is offline"},
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = GatewayClient("http://gateway-ws:8080", "secret", http=http)
    with pytest.raises(GatewayError) as error:
        await client.place_reservation(
            "point-1",
            operation_id="op-1",
            table_number="5",
            starts_at="2026-12-20T18:00:00+00:00",
            duration_minutes=60,
        )
    assert error.value.error_code == "point_offline"
    await client.aclose()


@pytest.mark.asyncio
async def test_gateway_client_disabled_without_url() -> None:
    client = GatewayClient("", "secret")
    assert client.enabled is False
    await client.aclose()
