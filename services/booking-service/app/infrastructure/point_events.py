from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import aio_pika
from aio_pika.abc import (
    AbstractIncomingMessage,
    AbstractRobustChannel,
    AbstractRobustConnection,
    AbstractRobustQueue,
)

log = logging.getLogger(__name__)

POINT_EVENTS_EXCHANGE = "platform.events"
RESERVATION_EVENTS_QUEUE = "booking-service.point-events"
RESERVATION_ROUTING_KEYS = ("point.reservation.*",)

PointEventHandler = Callable[[dict[str, Any]], Awaitable[None]]


class PointEventConsumer:
    """Consumes ``point.*`` events that gateway-ws publishes to platform.events.

    gateway-ws republishes point pushes (``ReservationStatusChanged`` and
    friends) as JSON with ``point_id``/``occurred_at`` headers, so the booking
    service can keep its reservations in sync with the local application.
    """

    def __init__(self, url: str, handler: PointEventHandler) -> None:
        self._url = url
        self._handler = handler
        self._connection: AbstractRobustConnection | None = None
        self._channel: AbstractRobustChannel | None = None
        self._queue: AbstractRobustQueue | None = None

    @property
    def started(self) -> bool:
        return self._connection is not None and not self._connection.is_closed

    async def start(self) -> None:
        connection = await aio_pika.connect_robust(self._url)
        self._connection = connection
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=32)
        self._channel = channel
        exchange = await channel.declare_exchange(
            POINT_EVENTS_EXCHANGE,
            aio_pika.ExchangeType.TOPIC,
            durable=True,
        )
        queue = await channel.declare_queue(
            RESERVATION_EVENTS_QUEUE,
            durable=True,
        )
        for routing_key in RESERVATION_ROUTING_KEYS:
            await queue.bind(exchange, routing_key=routing_key)
        await queue.consume(self._on_message)
        self._queue = queue
        log.info(
            "point events consumer is ready: queue=%s keys=%s",
            RESERVATION_EVENTS_QUEUE,
            ",".join(RESERVATION_ROUTING_KEYS),
        )

    async def stop(self) -> None:
        connection, self._connection = self._connection, None
        self._channel = None
        self._queue = None
        if connection is not None and not connection.is_closed:
            await connection.close()

    async def _on_message(self, message: AbstractIncomingMessage) -> None:
        try:
            event = parse_point_event(message)
        except (ValueError, UnicodeDecodeError):
            log.warning(
                "dropping malformed point event routing_key=%s",
                message.routing_key,
            )
            await message.reject(requeue=False)
            return
        try:
            await self._handler(event)
        except Exception:
            log.exception(
                "failed to apply %s for point=%s",
                event.get("event_type"),
                event.get("point_id"),
            )
            await message.reject(requeue=False)
            return
        await message.ack()


def parse_point_event(message: AbstractIncomingMessage) -> dict[str, Any]:
    routing_key = message.routing_key or ""
    if not routing_key.startswith("point."):
        raise ValueError(f"unexpected routing key: {routing_key}")
    headers = message.headers or {}
    point_id = headers.get("point_id")
    if not point_id:
        raise ValueError("point_id header is required")
    body = json.loads(message.body.decode("utf-8"))
    if not isinstance(body, dict):
        raise ValueError("event body must be a JSON object")
    return {
        **body,
        "point_id": str(point_id),
        "event_type": routing_key[len("point.") :],
        "occurred_at": headers.get("occurred_at"),
        "event_id": message.message_id,
    }
