"""Consume point order events from ``platform.events``.

The point application sends its outbox over the WebSocket to ``gateway-ws``.
The gateway publishes each event to ``platform.events`` with the routing key
``point.<type>``. This consumer owns the ``point.order.#`` slice and applies
status transitions to the cloud order.

Delivery is at-least-once: ``OrderService.handle_point_event`` deduplicates by
``event_id`` through ``order_status_history``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from typing import Any
from uuid import UUID

import aio_pika
from aio_pika import ExchangeType

from app.core.service import OrderService
from app.db.database import session_factory

log = logging.getLogger("order-point-events")

RABBITMQ_URL = os.getenv(
    "RABBITMQ_URL",
    "amqp://guest:guest@localhost:5672/",
)
QUEUE_NAME = os.getenv("POINT_EVENTS_QUEUE", "order-service.point-events")
CONSUMER_ENABLED = os.getenv("POINT_EVENTS_CONSUMER", "1") == "1"

# Events whose name already encodes the target status.
CANCEL_EVENT_TYPES = frozenset(
    {
        "order.cancelled",
        "order.canceled",
        "order_cancelled",
        "order_canceled",
    }
)

# The point tracks per-item statuses (kitchen display); the cloud order has
# no item status column, so these events are acknowledged and skipped.
ITEM_STATUS_EVENT_TYPES = frozenset(
    {
        "order_item.status_changed",
        "order_item.status",
        "order_item_status_changed",
    }
)

_task: asyncio.Task[None] | None = None


def build_payload(
    *,
    routing_key: str,
    message_id: str | None,
    headers: dict[str, Any] | None,
    body: dict[str, Any],
) -> dict[str, Any]:
    """Turn a gateway ``platform.events`` message into a point event."""
    header_map = headers or {}
    point_id = str(
        header_map.get("point_id")
        or header_map.get("pointId")
        or body.get("point_id")
        or body.get("pointId")
        or ""
    )
    order_id = body.get("order_id") or body.get("orderId")
    if not order_id and isinstance(body.get("order"), dict):
        order = body["order"]
        order_id = order.get("order_id") or order.get("orderId") or order.get("id")
    event_type = routing_key.removeprefix("point.")
    status = body.get("status")
    if status is None:
        status = body.get("newStatus") or body.get("new_status")
    if not status and event_type in CANCEL_EVENT_TYPES:
        # ``order.cancelled`` from the point carries no status field: the
        # event name itself is the target state.
        status = "cancelled"
    return {
        "event_id": message_id or str(body.get("event_id") or ""),
        "point_id": point_id,
        "order_id": str(order_id or ""),
        "status": str(status or ""),
        "reason": body.get("reason")
        or body.get("cancelReason")
        or body.get("cancel_reason"),
        "event_type": event_type,
    }


def validate_payload(payload: dict[str, Any]) -> None:
    if not payload["event_id"]:
        raise ValueError("event_id is required")
    if not payload["point_id"]:
        raise ValueError("point_id is required")
    if not payload["order_id"]:
        raise ValueError("order_id is required")
    UUID(payload["order_id"])


async def _handle_message(message: aio_pika.abc.AbstractIncomingMessage) -> None:
    try:
        body = json.loads(message.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        log.error("rejecting malformed point event: not JSON")
        await message.reject(requeue=False)
        return
    if not isinstance(body, dict):
        log.error("rejecting malformed point event: body is not an object")
        await message.reject(requeue=False)
        return

    payload = build_payload(
        routing_key=message.routing_key or "",
        message_id=message.message_id,
        headers=dict(message.headers or {}),
        body=body,
    )
    if payload["event_type"] in ITEM_STATUS_EVENT_TYPES:
        # Item status is local kitchen-display state; the cloud order only
        # tracks whole-order status. Ack so the event is not left unhandled.
        log.debug(
            "skipping item status event routing_key=%s event_id=%s",
            message.routing_key,
            payload["event_id"],
        )
        await message.ack()
        return
    if not payload["status"]:
        # A point event that is not a status transition is outside this
        # consumer's contract. Ack it so it does not block the queue.
        log.warning(
            "ignoring point event without status routing_key=%s event_id=%s",
            message.routing_key,
            payload["event_id"],
        )
        await message.ack()
        return

    try:
        validate_payload(payload)
    except (ValueError, TypeError) as error:
        log.error("rejecting invalid point event: %s", error)
        await message.reject(requeue=False)
        return

    try:
        async with session_factory() as session:
            await OrderService(session).handle_point_event(payload)
    except (ValueError, KeyError, TypeError) as error:
        log.error("rejecting point event with invalid payload: %s", error)
        await message.reject(requeue=False)
        return
    except Exception:
        log.exception("point event processing failed; requeueing")
        await message.nack(requeue=True)
        return

    await message.ack()


async def run() -> None:
    delay = 1.0
    while True:
        try:
            connection = await aio_pika.connect_robust(RABBITMQ_URL)
            try:
                channel = await connection.channel()
                await channel.set_qos(prefetch_count=50)

                events_exchange = await channel.declare_exchange(
                    "platform.events",
                    ExchangeType.TOPIC,
                    durable=True,
                )
                dead_exchange = await channel.declare_exchange(
                    "platform.dead",
                    ExchangeType.TOPIC,
                    durable=True,
                )
                dead_queue = await channel.declare_queue(
                    "platform.dead-letter",
                    durable=True,
                )
                await dead_queue.bind(dead_exchange, routing_key="#")

                queue = await channel.declare_queue(
                    QUEUE_NAME,
                    durable=True,
                    arguments={"x-dead-letter-exchange": "platform.dead"},
                )
                await queue.bind(events_exchange, routing_key="point.order.#")
                await queue.bind(events_exchange, routing_key="point.order_item.#")
                await queue.consume(_handle_message)
                log.info("consuming %s from platform.events", QUEUE_NAME)
                delay = 1.0
                await asyncio.Event().wait()
            finally:
                await connection.close()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception(
                "point events consumer failed; retrying in %.0fs",
                delay,
            )
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)


async def start_consumer() -> None:
    global _task
    if not CONSUMER_ENABLED or _task is not None:
        return
    _task = asyncio.create_task(run(), name="order-point-events")


async def stop_consumer() -> None:
    global _task
    task = _task
    _task = None
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task
