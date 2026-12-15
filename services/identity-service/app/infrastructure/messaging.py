import asyncio
import json
from typing import Any

import pika
from redis.asyncio import Redis

from app.core.types import KEY_ROTATED, PendingEvent


class RedisJwksCache:
    def __init__(self, url: str) -> None:
        self._client = Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5)

    async def set_current(self, issuer: str, revision: str, snapshot: dict[str, Any]) -> None:
        # Fixed-width revisions compare exactly without Lua floating-point rounding.
        # The hash tag keeps both keys in the same Redis Cluster slot.
        script = """
        local previous = redis.call('GET', KEYS[2])
        if not previous or ARGV[1] > previous then
            redis.call('SET', KEYS[1], ARGV[2], 'EX', 60)
            redis.call('SET', KEYS[2], ARGV[1], 'EX', 60)
            return 1
        end
        return 0
        """
        await self._client.eval(script, 2, f'jwks:{{{issuer}}}',
                                f'jwks-version:{{{issuer}}}', revision, json.dumps(snapshot))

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
