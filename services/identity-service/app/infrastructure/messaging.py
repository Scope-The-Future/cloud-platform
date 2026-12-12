import asyncio
import json
from typing import Any

import pika
from redis.asyncio import Redis

from app.core.types import KEY_ROTATED, PendingEvent


class RedisJwksCache:
    def __init__(self, url: str) -> None:
        self._client = Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5)

    async def set_current(self, snapshot: dict[str, Any]) -> None:
        await self._client.set('jwks:current', json.dumps(snapshot), ex=60)

    async def close(self) -> None:
        await self._client.aclose()


class RabbitEventPublisher:
    def __init__(self, url: str) -> None:
        self._url = url

    async def publish(self, events: list[PendingEvent]) -> None:
        # All pika operations, including connection closure, stay on one thread.
        # No AsyncSession or ORM entity is passed to the blocking client.
        await asyncio.to_thread(self._publish, events)

    def _publish(self, events: list[PendingEvent]) -> None:
        params = pika.URLParameters(self._url)
        params.socket_timeout = 5
        params.stack_timeout = 10
        params.blocked_connection_timeout = 5
        connection = pika.BlockingConnection(params)
        try:
            channel = connection.channel()
            channel.exchange_declare(exchange='identity', exchange_type='topic', durable=True)
            channel.confirm_delivery()
            for event in events:
                channel.basic_publish(
                    exchange='identity', routing_key=KEY_ROTATED,
                    body=json.dumps(event.payload).encode(), mandatory=True,
                    properties=pika.BasicProperties(
                        content_type='application/json', delivery_mode=2, message_id=str(event.id),
                    ),
                )
        finally:
            if connection.is_open:
                connection.close()
