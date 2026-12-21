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


def test_camel_case_point_event_is_supported() -> None:
    order_id = str(uuid4())
    payload = build_payload(
        routing_key="point.order.status_changed",
        message_id="event-2",
        headers={"pointId": "point-1"},
        body={"orderId": order_id, "newStatus": "Cooking"},
    )
    assert payload["point_id"] == "point-1"
    assert payload["order_id"] == order_id
    assert payload["status"] == "Cooking"


def test_cancelled_event_without_status_maps_to_cancelled() -> None:
    order_id = str(uuid4())
    payload = build_payload(
        routing_key="point.order.cancelled",
        message_id="event-3",
        headers={"point_id": "point-1"},
        body={"order_id": order_id, "reason": "guest"},
    )
    assert payload["status"] == "cancelled"
    assert payload["reason"] == "guest"
    assert payload["event_type"] == "order.cancelled"


def test_item_status_event_is_recognized() -> None:
    from app.infrastructure.point_events_consumer import ITEM_STATUS_EVENT_TYPES

    order_id = str(uuid4())
    item_id = str(uuid4())
    payload = build_payload(
        routing_key="point.order_item.status_changed",
        message_id="event-4",
        headers={"point_id": "point-1"},
        body={
            "order_id": order_id,
            "item_id": item_id,
            "old_status": "accepted",
            "new_status": "in_progress",
        },
    )
    assert payload["event_type"] == "order_item.status_changed"
    assert payload["event_type"] in ITEM_STATUS_EVENT_TYPES
    assert payload["order_id"] == order_id


def test_local_enum_names_are_normalized() -> None:
    from app.core.service import normalize_point_status

    assert normalize_point_status("Accepted") == "sent_to_kitchen"
    assert normalize_point_status("InProgress") == "cooking"
    assert normalize_point_status("Cooking") == "cooking"
    assert normalize_point_status("Paid") == "paid"
    assert normalize_point_status("Cancelled") == "cancelled"
