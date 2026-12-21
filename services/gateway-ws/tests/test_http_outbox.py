from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from app.api import routes
from app.api.schemas import OutboxResult


class FakeRequest:
    def __init__(self, body: bytes, *, content_length: str | None = None) -> None:
        self.headers = {"content-length": content_length} if content_length else {}
        self.client = SimpleNamespace(host="10.8.0.15")
        self._body = body
        self.app = SimpleNamespace(state=SimpleNamespace())

    async def stream(self):
        yield self._body


@pytest.mark.asyncio
async def test_http_outbox_route_delegates_to_fleet_service() -> None:
    event_id = uuid.uuid4()
    point_id = uuid.uuid4()
    captured = {}

    async def receive_outbox(body, authorization, source_ip):
        captured["body"] = body
        captured["authorization"] = authorization
        captured["source_ip"] = source_ip
        return [
            OutboxResult(
                event_id=event_id,
                status="accepted",
            )
        ]

    request = FakeRequest(
        json.dumps(
            {
                "point_id": str(point_id),
                "events": [
                    {
                        "event_id": str(event_id),
                        "type": "order.paid",
                        "occurred_at": datetime.now(timezone.utc).isoformat(),
                        "data": {"order_id": str(uuid.uuid4())},
                    }
                ],
            }
        ).encode("utf-8")
    )
    request.app.state.fleet_settings = SimpleNamespace(
        max_outbox_body_bytes=1024 * 1024
    )
    request.app.state.fleet_service = SimpleNamespace(
        receive_outbox=receive_outbox
    )

    response = await routes.receive_outbox(request, "Bearer point-token")

    assert response.results[0].event_id == event_id
    assert response.results[0].status == "accepted"
    assert captured["authorization"] == "Bearer point-token"
    assert str(captured["source_ip"]) == "10.8.0.15"
    assert str(captured["body"].point_id) == str(point_id)


@pytest.mark.asyncio
async def test_http_outbox_route_rejects_oversized_body() -> None:
    request = FakeRequest(b"{}", content_length="2048")
    request.app.state.fleet_settings = SimpleNamespace(max_outbox_body_bytes=1024)
    request.app.state.fleet_service = SimpleNamespace()

    with pytest.raises(routes.ApiError) as error:
        await routes.receive_outbox(request, None)

    assert error.value.status_code == 413
    assert error.value.error_code == "too_many_events"
