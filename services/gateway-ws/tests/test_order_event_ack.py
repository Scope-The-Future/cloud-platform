from __future__ import annotations

import pytest
from google.protobuf.json_format import ParseDict

import app.main as main


class FakeConn:
    def __init__(self, acknowledge: bool = True) -> None:
        self.pending_order_acks = {}
        self.acknowledge = acknowledge
        self.sent = None

    async def send(self, frame) -> None:
        self.sent = frame
        if not self.acknowledge:
            return
        for future in self.pending_order_acks.values():
            if not future.done():
                future.set_result(True)


@pytest.mark.asyncio
async def test_send_order_event_waits_for_point_ack() -> None:
    conn = FakeConn(acknowledge=True)
    main.connections["point-1"] = conn
    try:
        accepted = await main.send_order_event(
            "point-1",
            "event-1",
            "order.paid",
            {"order_id": "order-1"},
        )
    finally:
        main.connections.pop("point-1", None)
    assert accepted is True
    assert conn.sent.WhichOneof("body") == "order_event"
    assert conn.sent.order_event.event_id == "event-1"


@pytest.mark.asyncio
async def test_send_order_event_times_out_without_ack(monkeypatch) -> None:
    monkeypatch.setattr(main, "ORDER_EVENT_ACK_TIMEOUT_SEC", 0.01)
    conn = FakeConn(acknowledge=False)
    main.connections["point-1"] = conn
    try:
        accepted = await main.send_order_event(
            "point-1",
            "event-1",
            "order.paid",
            {"order_id": "order-1"},
        )
    finally:
        main.connections.pop("point-1", None)
    assert accepted is False
    assert conn.pending_order_acks == {}


@pytest.mark.asyncio
async def test_protocol_v1_connection_cannot_acknowledge_order_events() -> None:
    conn = FakeConn(acknowledge=True)
    conn.protocol_version = 1
    main.connections["point-1"] = conn
    try:
        with pytest.raises(ConnectionError):
            await main.send_order_event(
                "point-1",
                "event-1",
                "order.paid",
                {"order_id": "order-1"},
            )
    finally:
        main.connections.pop("point-1", None)
    assert conn.sent is None


def test_legacy_protocol_v1_remains_supported() -> None:
    assert main.is_supported_protocol_version(1)
    assert main.is_supported_protocol_version(2)
    assert not main.is_supported_protocol_version(3)


class FakeResponse:
    is_success = True
    reason_phrase = "OK"

    def json(self):
        return {"stored": True, "items": 1}


class FakeHTTP:
    def __init__(self) -> None:
        self.calls = []

    async def request(self, method, url, *, json=None, headers=None, timeout=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "body": json,
                "headers": headers,
            }
        )
        return FakeResponse()


@pytest.mark.asyncio
async def test_menu_snapshot_is_forwarded_to_menu_service(monkeypatch) -> None:
    http = FakeHTTP()
    monkeypatch.setattr(main, "http", http)
    monkeypatch.setattr(main, "MENU_SERVICE_URL", "http://menu:8000")

    conn = FakeConn()
    conn.point_id = "point-1"
    frame = main.ws_pb.Frame()
    frame.menu_snapshot.request_id = "menu-1"
    frame.menu_snapshot.point_id = "point-1"
    frame.menu_snapshot.version = 3
    ParseDict(
        {"accepts_online_orders": True, "items": [{"dish_id": "dish-1"}]},
        frame.menu_snapshot.payload,
    )

    await main._receive_menu_snapshot(conn, frame)

    assert len(http.calls) == 1
    call = http.calls[0]
    assert call["method"] == "PUT"
    assert call["url"] == "http://menu:8000/internal/v1/points/point-1/menu"
    assert call["body"]["version"] == 3
    assert call["body"]["payload"]["items"][0]["dish_id"] == "dish-1"
    assert conn.sent.business_response.success
