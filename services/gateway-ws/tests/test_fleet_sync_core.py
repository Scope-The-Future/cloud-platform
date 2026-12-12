import unittest
from datetime import datetime, timezone
from ipaddress import ip_address, ip_network
from types import SimpleNamespace
from uuid import UUID
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from pydantic import ValidationError

from app.api.schemas import OutboxRequest
from app.core.security import (
    create_point_token,
    create_push_token,
    hash_point_token,
    ip_is_allowed,
    token_matches,
)
from app.core.service import EVENT_TYPE_PATTERN, FleetSyncService
from app.db.models import Point, PointUpdate
from app.infrastructure.repositories import PointRepository, PointUpdateRepository


class FleetSyncCoreTests(unittest.TestCase):
    def test_outbox_rejects_repeated_event_ids_in_one_batch(self) -> None:
        event_id = "a7a5a58e-08d1-4b79-9f4f-c2024b09a9fd"
        event = {
            "event_id": event_id,
            "type": "order.created",
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "data": {},
        }

        with self.assertRaises(ValidationError):
            OutboxRequest.model_validate(
                {
                    "point_id": "b7a5a58e-08d1-4b79-9f4f-c2024b09a9fd",
                    "events": [event, event.copy()],
                }
            )

    def test_point_token_is_random_and_hash_verification_is_one_way(self) -> None:
        first = create_point_token()
        second = create_point_token()

        self.assertNotEqual(first, second)
        self.assertTrue(token_matches(first, hash_point_token(first)))
        self.assertFalse(token_matches(second, hash_point_token(first)))

    def test_push_token_is_bound_to_secret_and_point(self) -> None:
        point_id = UUID("a7a5a58e-08d1-4b79-9f4f-c2024b09a9fd")

        token = create_push_token("test-secret", point_id)

        self.assertEqual(token, create_push_token("test-secret", point_id))
        self.assertNotEqual(token, create_push_token("other-secret", point_id))
        self.assertNotEqual(
            token,
            create_push_token("test-secret", UUID("b7a5a58e-08d1-4b79-9f4f-c2024b09a9fd")),
        )

    def test_event_types_cannot_inject_rabbit_routing_wildcards(self) -> None:
        self.assertIsNotNone(EVENT_TYPE_PATTERN.fullmatch("order.status_changed"))
        self.assertIsNone(EVENT_TYPE_PATTERN.fullmatch("order.#"))
        self.assertIsNone(EVENT_TYPE_PATTERN.fullmatch(".order.created"))

    def test_retry_schedule_caps_at_five_minutes(self) -> None:
        delays = [
            PointUpdateRepository._retry_delay(attempt)
            for attempt in (1, 2, 3, 4, 20)
        ]

        self.assertEqual(delays, [5, 15, 60, 300, 300])

    def test_point_ip_must_be_in_an_allowed_network(self) -> None:
        settings = SimpleNamespace(
            allowed_point_nets=(ip_network("10.8.0.0/24"),),
            dev_mode=False,
        )

        self.assertTrue(ip_is_allowed(ip_address("10.8.0.15"), settings))
        self.assertFalse(ip_is_allowed(ip_address("192.168.1.15"), settings))


class GatewayDeliveryFixTests(IsolatedAsyncioTestCase):
    async def test_point_from_another_gateway_is_not_marked_online(self) -> None:
        point = Point(
            point_id=UUID("a7a5a58e-08d1-4b79-9f4f-c2024b09a9fd"),
            status="active",
            point_token_hash="hash",
            vpn_ip="10.8.0.15",
            gateway_id="gateway-2",
            is_online=True,
        )

        class Result:
            def scalar_one_or_none(self) -> Point:
                return point

        class Session:
            async def execute(self, _statement: object) -> Result:
                return Result()

        updated = await PointRepository(Session()).set_presence(
            point.point_id,
            "gateway-1",
            online=False,
            seen_at=None,
        )

        self.assertFalse(updated)
        self.assertTrue(point.is_online)

    async def test_non_object_point_response_is_recorded_for_retry(self) -> None:
        class Response:
            def raise_for_status(self) -> None:
                return None

            def json(self) -> list[object]:
                return []

        class HttpClient:
            async def post(self, *_args: object, **_kwargs: object) -> Response:
                return Response()

        settings = SimpleNamespace(
            point_sync_scheme="http",
            point_sync_port=8080,
            point_sync_path="/sync/v1/updates",
            push_secret="test-secret",
        )
        service = FleetSyncService(settings, None, None, HttpClient())
        service._record_delivery_failure = AsyncMock()
        point_id = UUID("a7a5a58e-08d1-4b79-9f4f-c2024b09a9fd")
        point = Point(point_id=point_id, vpn_ip="10.8.0.15")
        update = PointUpdate(
            update_id=1,
            point_id=point_id,
            kind="rights",
            priority=0,
            version=None,
            created_at=datetime.now(timezone.utc),
            payload={},
            source_message_id="message",
            source_item_index=0,
        )

        await service._send_updates(point, [update])

        service._record_delivery_failure.assert_awaited_once()
        self.assertFalse(
            service._record_delivery_failure.await_args.kwargs["permanent"]
        )


if __name__ == "__main__":
    unittest.main()
