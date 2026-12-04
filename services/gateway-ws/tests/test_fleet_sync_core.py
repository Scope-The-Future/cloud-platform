import unittest
from datetime import datetime, timezone
from uuid import UUID

from pydantic import ValidationError

from app.api.schemas import OutboxRequest
from app.core.security import (
    create_point_token,
    create_push_token,
    hash_point_token,
    token_matches,
)
from app.core.service import EVENT_TYPE_PATTERN
from app.infrastructure.repositories import PointUpdateRepository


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


if __name__ == "__main__":
    unittest.main()
