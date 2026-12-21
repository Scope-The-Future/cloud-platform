from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

import app.main as main
from app.core.errors import ApiError, PointBusinessError


class FakeConn:
    """Minimal connection double that resolves business requests on send."""

    def __init__(self, point_id: str = "point-1", protocol_version: int = 2) -> None:
        self.point_id = point_id
        self.protocol_version = protocol_version
        self.pending_business_responses = {}
        self.sent = []
        self.responder = None

    async def send(self, frame) -> None:
        self.sent.append(frame)
        if self.responder is None:
            return
        response = self.responder(frame)
        if response is not None:
            main._receive_business_response(self, response)


def _response(request_id: str, operation: str, **kwargs) -> main.ws_pb.BusinessResponse:
    frame = main._business_response(request_id, operation, **kwargs)
    return frame.business_response


@pytest.fixture()
def connected_point():
    conn = FakeConn()
    main.connections[conn.point_id] = conn
    try:
        yield conn
    finally:
        main.connections.pop(conn.point_id, None)


class FakeFleet:
    def __init__(self) -> None:
        self.events = []

    async def publish_point_event(self, **kwargs) -> None:
        self.events.append(kwargs)


@pytest.fixture()
def fleet(monkeypatch):
    service = FakeFleet()
    monkeypatch.setattr(
        main.app,
        "state",
        SimpleNamespace(fleet_service=service),
        raising=False,
    )
    return service


def test_normalize_order_event_unwraps_broker_payload() -> None:
    event_type, payload = main.normalize_order_event(
        "order.paid",
        {"event_type": "order.paid", "payload": {"order_id": "o-1", "point_id": "p-1"}},
    )
    assert event_type == "order_paid"
    assert payload == {"order_id": "o-1", "point_id": "p-1"}

    event_type, payload = main.normalize_order_event(
        "order.cancelled",
        {"order_id": "o-2"},
    )
    assert event_type == "order_cancelled"
    assert payload == {"order_id": "o-2"}

    # Unknown events pass through unchanged and keep a flat body intact.
    event_type, payload = main.normalize_order_event("order.status_changed", {"order_id": "o-3"})
    assert event_type == "order.status_changed"
    assert payload == {"order_id": "o-3"}


@pytest.mark.asyncio
async def test_send_order_event_normalizes_paid_wrapper(monkeypatch) -> None:
    conn = FakeConn()
    conn.pending_order_acks = {}
    main.connections["point-1"] = conn
    try:
        async def send(frame):
            conn.sent.append(frame)
            for future in conn.pending_order_acks.values():
                if not future.done():
                    future.set_result(True)

        conn.send = send
        accepted = await main.send_order_event(
            "point-1",
            "event-1",
            "order.paid",
            {"event_type": "order.paid", "payload": {"order_id": "order-1"}},
        )
    finally:
        main.connections.pop("point-1", None)

    assert accepted is True
    sent = conn.sent[-1]
    assert sent.WhichOneof("body") == "order_event"
    assert sent.order_event.event_type == "order_paid"
    assert sent.order_event.payload.fields["order_id"].string_value == "order-1"


@pytest.mark.asyncio
async def test_send_business_request_correlates_response(connected_point) -> None:
    conn = connected_point
    conn.responder = lambda frame: _response(
        frame.get_reservation_status.request_id,
        "fetch_reservation_status",
        payload={"reservation_id": "res-1", "status": "confirmed"},
    )
    result = await main.request_point_reservation_status("point-1", "res-1")

    assert result == {"reservation_id": "res-1", "status": "confirmed"}
    sent = conn.sent[-1]
    assert sent.WhichOneof("body") == "get_reservation_status"
    assert sent.get_reservation_status.reservation_id == "res-1"
    assert conn.pending_business_responses == {}


@pytest.mark.asyncio
async def test_send_business_request_ignores_mismatched_request_id(connected_point) -> None:
    conn = connected_point

    def responder(frame):
        # Response with a different request_id must not resolve the pending future.
        return _response("other-request", "fetch_reservation_status", payload={"ok": True})

    conn.responder = responder
    monkeypatch_timeout = 0.01
    original = main.BUSINESS_TIMEOUT_SEC
    main.BUSINESS_TIMEOUT_SEC = monkeypatch_timeout
    try:
        with pytest.raises(PointBusinessError) as error:
            await main.request_point_reservation_status("point-1", "res-1")
    finally:
        main.BUSINESS_TIMEOUT_SEC = original
    assert error.value.error_code == "point_timeout"


@pytest.mark.asyncio
async def test_send_business_request_requires_online_v2_point() -> None:
    with pytest.raises(PointBusinessError) as offline:
        await main.request_point_reservation_status("missing", "res-1")
    assert offline.value.error_code == "point_offline"

    conn = FakeConn(point_id="point-v1", protocol_version=1)
    main.connections["point-v1"] = conn
    try:
        with pytest.raises(PointBusinessError) as v1:
            await main.request_point_reservation_status("point-v1", "res-1")
    finally:
        main.connections.pop("point-v1", None)
    assert v1.value.error_code == "unsupported_protocol"
    assert conn.sent == []


@pytest.mark.asyncio
async def test_point_error_response_becomes_point_business_error(connected_point) -> None:
    conn = connected_point
    conn.responder = lambda frame: _response(
        frame.place_reservation.request_id,
        "place_reservation",
        error_code="conflict",
        message="Table is reserved",
    )
    with pytest.raises(PointBusinessError) as error:
        await main.place_point_reservation(
            "point-1",
            operation_id=str(uuid4()),
            table_number="5",
            starts_at=datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc),
            duration_minutes=90,
        )
    assert error.value.error_code == "conflict"
    assert "reserved" in error.value.message

    sent = conn.sent[-1]
    assert sent.WhichOneof("body") == "place_reservation"
    reservation = sent.place_reservation
    assert reservation.point_id == "point-1"
    assert reservation.idempotency_key == reservation.reservation.fields["operation_id"].string_value
    assert reservation.reservation.fields["table_number"].string_value == "5"
    assert reservation.reservation.fields["starts_at"].string_value == "2026-12-20T18:00:00Z"
    assert reservation.reservation.fields["duration_minutes"].number_value == 90


@pytest.mark.asyncio
async def test_cancel_and_availability_and_menu_and_order_frames(connected_point) -> None:
    conn = connected_point

    def responder(frame):
        kind = frame.WhichOneof("body")
        if kind == "cancel_reservation":
            rid = frame.cancel_reservation.request_id
            return _response(rid, "cancel_reservation", payload={"status": "Cancelled"})
        if kind == "get_tables_availability":
            rid = frame.get_tables_availability.request_id
            return _response(rid, "fetch_tables_availability", payload={"tables": []})
        if kind == "menu_request":
            return _response(frame.menu_request.request_id, "fetch_menu", payload={"items": []})
        if kind == "place_online_order":
            return _response(
                frame.place_online_order.request_id,
                "create_order",
                payload={"order_id": "o-1"},
            )
        if kind == "get_order_status":
            return _response(
                frame.get_order_status.request_id,
                "fetch_order_status",
                payload={"status": "cooking"},
            )
        return None

    conn.responder = responder

    assert (await main.cancel_point_reservation("point-1", "res-1", "guest"))["status"] == "Cancelled"
    assert conn.sent[-1].cancel_reservation.reason == "guest"

    tables = await main.get_point_tables_availability("point-1", 1000, 2000, 2)
    assert tables == {"tables": []}
    availability = conn.sent[-1].get_tables_availability
    assert (availability.from_unix_ms, availability.to_unix_ms, availability.guest_count) == (1000, 2000, 2)

    assert (await main.request_point_menu("point-1")) == {"items": []}

    order = await main.place_point_online_order(
        "point-1",
        {"items": [{"dish_id": "d-1", "quantity": 1}]},
        guest_id="guest-1",
        idempotency_key="op-1",
    )
    assert order == {"order_id": "o-1"}
    place = conn.sent[-1].place_online_order
    assert (place.guest_id, place.idempotency_key, place.point_id) == ("guest-1", "op-1", "point-1")
    assert place.order.fields["items"].list_value.values[0].struct_value.fields["dish_id"].string_value == "d-1"

    status = await main.get_point_order_status("point-1", "o-1", guest_id="guest-1")
    assert status == {"status": "cooking"}
    get_status = conn.sent[-1].get_order_status
    assert (get_status.guest_id, get_status.order_id) == ("guest-1", "o-1")


@pytest.mark.asyncio
async def test_point_pushes_are_published_to_platform_events(connected_point, fleet) -> None:
    conn = connected_point
    order_event_id = str(uuid4())
    message = main.ws_pb.OrderStatusChanged(
        event_id=order_event_id,
        order_id="o-1",
        item_id="i-1",
        old_status="accepted",
        new_status="in_progress",
        at_unix_ms=1_700_000_000_000,
        point_id="point-1",
    )
    await main._receive_order_status_changed(conn, message)

    assert len(fleet.events) == 1
    event = fleet.events[0]
    assert event["point_id"] == "point-1"
    assert event["event_id"] == order_event_id
    assert event["event_type"] == "order_item.status_changed"
    assert event["data"] == {
        "order_id": "o-1",
        "item_id": "i-1",
        "old_status": "accepted",
        "new_status": "in_progress",
        "at": "2023-11-14T22:13:20.000Z",
    }

    # Empty item_id means the whole order changed.
    whole = main.ws_pb.OrderStatusChanged(
        event_id=str(uuid4()),
        order_id="o-1",
        old_status="accepted",
        new_status="cooking",
        point_id="point-1",
    )
    await main._receive_order_status_changed(conn, whole)
    assert fleet.events[-1]["event_type"] == "order.status_changed"
    assert "item_id" not in fleet.events[-1]["data"]

    reservation = main.ws_pb.ReservationStatusChanged(
        event_id=str(uuid4()),
        reservation_id="res-1",
        table_number="5",
        old_status="confirmed",
        new_status="cancelled",
        reason="guest",
        at_unix_ms=1_700_000_000_000,
        point_id="point-1",
    )
    await main._receive_reservation_status_changed(conn, reservation)
    assert fleet.events[-1]["event_type"] == "reservation.status_changed"
    assert fleet.events[-1]["data"]["reason"] == "guest"
    assert fleet.events[-1]["data"]["new_status"] == "cancelled"

    table = main.ws_pb.TableStatusChanged(
        event_id=str(uuid4()),
        table_number="5",
        occupancy="reserved",
        active_reservation_id="res-1",
        active_reservation_status="confirmed",
        at_unix_ms=1_700_000_000_000,
        point_id="point-1",
    )
    await main._receive_table_status_changed(conn, table)
    assert fleet.events[-1]["event_type"] == "table.status_changed"
    assert fleet.events[-1]["data"]["occupancy"] == "reserved"
    assert fleet.events[-1]["data"]["active_reservation_id"] == "res-1"


@pytest.mark.asyncio
async def test_point_pushes_ignore_foreign_point_and_missing_ids(connected_point, fleet) -> None:
    conn = connected_point
    await main._receive_order_status_changed(
        conn,
        main.ws_pb.OrderStatusChanged(
            event_id=str(uuid4()), order_id="o-1", new_status="cooking", point_id="other-point"
        ),
    )
    await main._receive_order_status_changed(
        conn,
        main.ws_pb.OrderStatusChanged(event_id="", order_id="o-1", new_status="cooking", point_id="point-1"),
    )
    await main._receive_order_status_changed(
        conn,
        main.ws_pb.OrderStatusChanged(event_id=str(uuid4()), order_id="", new_status="cooking", point_id="point-1"),
    )
    await main._receive_reservation_status_changed(
        conn,
        main.ws_pb.ReservationStatusChanged(
            event_id=str(uuid4()), reservation_id="res-1", new_status="", point_id="point-1"
        ),
    )
    await main._receive_table_status_changed(
        conn,
        main.ws_pb.TableStatusChanged(event_id=str(uuid4()), table_number="", point_id="point-1"),
    )
    assert fleet.events == []


def test_point_error_status_mapping_and_call_point() -> None:
    assert main._point_error_status("point_offline") == 503
    assert main._point_error_status("unsupported_protocol") == 503
    assert main._point_error_status("point_timeout") == 504
    assert main._point_error_status("not_found") == 404
    assert main._point_error_status("bad_request") == 400
    assert main._point_error_status("conflict") == 409
    assert main._point_error_status("point_id_mismatch") == 409
    assert main._point_error_status("something_else") == 502

    async def failing():
        raise PointBusinessError("not_found", "reservation missing")

    with pytest.raises(ApiError) as error:
        import asyncio

        asyncio.run(main._call_point(failing()))
    assert error.value.status_code == 404
    assert error.value.error_code == "not_found"
    assert error.value.message == "reservation missing"


def test_receive_business_response_ignores_unknown_request() -> None:
    conn = FakeConn()
    response = main.ws_pb.BusinessResponse(request_id="unknown", success=True)
    main._receive_business_response(conn, response)  # must not raise
