from __future__ import annotations

import asyncio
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
    connection = await aio_pika.connect_robust(RABBITMQ_URL)
    try:
        while True:
            await publish_batch(connection)
            await asyncio.sleep(PUBLISH_INTERVAL_SECONDS)
    finally:
        await connection.close()


if __name__ == "__main__":
    asyncio.run(run())
