from __future__ import annotations

from uuid import uuid4

import pytest

from app.core.service import POINT_PAYMENT_STATUSES, POINT_STATUS_ALIASES
from app.infrastructure.point_events_consumer import build_payload, validate_payload


def test_build_payload_uses_gateway_headers() -> None:
    order_id = str(uuid4())
    payload = build_payload(
        routing_key="point.order.status_changed",
        message_id="event-1",
        headers={"point_id": "point-1"},
        body={"order_id": order_id, "status": "cooking"},
    )
    assert payload == {
        "event_id": "event-1",
        "point_id": "point-1",
        "order_id": order_id,
        "status": "cooking",
        "reason": None,
        "event_type": "order.status_changed",
    }


def test_validate_payload_rejects_missing_fields() -> None:
    with pytest.raises(ValueError):
        validate_payload(
            {
                "event_id": "",
                "point_id": "point-1",
                "order_id": str(uuid4()),
            }
        )
    with pytest.raises(ValueError):
        validate_payload(
            {
                "event_id": "event-1",
                "point_id": "",
                "order_id": str(uuid4()),
            }
        )


def test_point_status_vocabulary_is_translated() -> None:
    assert POINT_STATUS_ALIASES["accepted"] == "sent_to_kitchen"
    assert "paid" in POINT_PAYMENT_STATUSES
