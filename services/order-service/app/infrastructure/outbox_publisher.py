from __future__ import annotations

import asyncio
import contextlib
import json
import os
from datetime import datetime, timezone

import aio_pika
from aio_pika import DeliveryMode, Message

from app.db.database import session_factory
from app.infrastructure.repositories import OrderRepository

RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/")
PUBLISH_BATCH_SIZE = int(os.getenv("OUTBOX_BATCH_SIZE", "100"))
PUBLISH_INTERVAL_SECONDS = float(os.getenv("OUTBOX_PUBLISH_INTERVAL", "2"))

_task: asyncio.Task[None] | None = None


async def publish_batch(connection: aio_pika.abc.AbstractRobustConnection) -> int:
    channel = await connection.channel()
    published = 0
    try:
        async with session_factory() as session:
            async with session.begin():
                messages = await OrderRepository(session).claim_outbox(PUBLISH_BATCH_SIZE)
                for outbox in messages:
                    exchange = await channel.declare_exchange(
                        outbox.exchange,
                        aio_pika.ExchangeType.TOPIC,
                        durable=True,
                    )
                    await exchange.publish(
                        Message(
                            json.dumps(outbox.body).encode("utf-8"),
                            content_type="application/json",
                            message_id=outbox.message_id,
                            delivery_mode=DeliveryMode.PERSISTENT,
                        ),
                        routing_key=outbox.routing_key,
                    )
                    outbox.published_at = datetime.now(timezone.utc)
                    published += 1
    finally:
        await channel.close()
    return published


async def run() -> None:
    delay = 1.0
    while True:
        connection: aio_pika.abc.AbstractRobustConnection | None = None
        try:
            connection = await aio_pika.connect_robust(RABBITMQ_URL)
            delay = 1.0
            while True:
                await publish_batch(connection)
                await asyncio.sleep(PUBLISH_INTERVAL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            # The order API must stay available when RabbitMQ is restarting.
            # Unpublished rows remain claimable and are retried after reconnect.
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)
        finally:
            if connection is not None and not connection.is_closed:
                await connection.close()


async def start_publisher() -> None:
    global _task
    if _task is None:
        _task = asyncio.create_task(run(), name="order-outbox-publisher")


async def stop_publisher() -> None:
    global _task
    task, _task = _task, None
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


if __name__ == "__main__":
    asyncio.run(run())
