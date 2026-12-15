from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any
from uuid import UUID

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message
from google.protobuf.message import DecodeError

from app.core.errors import BrokerUnavailable, InvalidMasterdata
from app.core.settings import Settings
from app import gateway_mq_pb2

log = logging.getLogger("fleet-sync.rabbitmq")

MasterdataHandler = Callable[[str, dict[str, Any]], Awaitable[None]]
GatewayEventHandler = Callable[[gateway_mq_pb2.GatewayEvent], Awaitable[None]]
OrderEventHandler = Callable[[str, str, str, dict[str, Any]], Awaitable[bool]]
ORDER_EVENT_MAX_ATTEMPTS = int(os.getenv("ORDER_EVENT_MAX_ATTEMPTS", "20"))


class RabbitMQ:
    def __init__(
        self,
        settings: Settings,
    ) -> None:
        self._settings = settings
        self._on_masterdata_handler: MasterdataHandler | None = None
        self._on_gateway_event_handler: GatewayEventHandler | None = None
        self._on_order_handler: OrderEventHandler | None = None
        self._connection: aio_pika.RobustConnection | None = None
        self._events_exchange: aio_pika.abc.AbstractExchange | None = None
        self._order_retry_exchange: aio_pika.abc.AbstractExchange | None = None
        self._dead_exchange: aio_pika.abc.AbstractExchange | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._point_locks: dict[str, asyncio.Lock] = {}

    def set_handlers(
        self,
        on_masterdata: MasterdataHandler,
        on_gateway_event: GatewayEventHandler,
        on_order: OrderEventHandler | None = None,
    ) -> None:
        self._on_masterdata_handler = on_masterdata
        self._on_gateway_event_handler = on_gateway_event
        self._on_order_handler = on_order

    @property
    def status(self) -> str:
        if self._connection is None or self._connection.is_closed:
            return "connecting"
        return "connected"

    async def connect(self) -> None:
        """Establish a connection and set up consumers once (used by ``run`` and tests)."""
        self._connection = await aio_pika.connect_robust(
            host=self._settings.rabbitmq_host,
            port=self._settings.rabbitmq_port,
            login=self._settings.rabbitmq_user,
            password=self._settings.rabbitmq_password,
            virtualhost=self._settings.rabbitmq_vhost,
            client_properties={"connection_name": "fleet-sync"},
        )
        try:
            await self._setup_consumers()
        except BaseException:
            await self.close()
            raise

    async def close(self) -> None:
        self._events_exchange = None
        self._order_retry_exchange = None
        self._dead_exchange = None
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        connection = self._connection
        self._connection = None
        if connection is not None:
            try:
                await connection.close()
            except Exception:
                log.exception("Error closing RabbitMQ connection")

    async def run(self) -> None:
        delay = 1.0
        while True:
            try:
                await self.connect()
                delay = 1.0
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("RabbitMQ connection failed; retrying in %.0fs", delay)
            finally:
                await self.close()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    async def _setup_consumers(self) -> None:
        if self._connection is None:
            raise BrokerUnavailable("RabbitMQ is not connected")
        if self._on_masterdata_handler is None or self._on_gateway_event_handler is None:
            raise RuntimeError("RabbitMQ consumers are missing their handlers")

        publish_channel = await self._connection.channel(publisher_confirms=True)
        self._events_exchange = await publish_channel.declare_exchange(
            "platform.events", ExchangeType.TOPIC, durable=True
        )
        self._order_retry_exchange = await publish_channel.declare_exchange(
            "platform.orders.retry", ExchangeType.TOPIC, durable=True
        )
        self._dead_exchange = await publish_channel.declare_exchange(
            "platform.dead", ExchangeType.TOPIC, durable=True
        )

        consume_channel = await self._connection.channel()
        await consume_channel.set_qos(prefetch_count=50)

        masterdata_exchange = await consume_channel.declare_exchange(
            "platform.masterdata", ExchangeType.TOPIC, durable=True
        )
        dead_exchange = await consume_channel.declare_exchange(
            "platform.dead", ExchangeType.TOPIC, durable=True
        )
        dead_queue = await consume_channel.declare_queue("platform.dead-letter", durable=True)
        await dead_queue.bind(dead_exchange, routing_key="#")

        masterdata_queue = await consume_channel.declare_queue(
            "fleet-sync.masterdata",
            durable=True,
            arguments={"x-dead-letter-exchange": "platform.dead"},
        )
        await masterdata_queue.bind(masterdata_exchange, routing_key="masterdata.#")
        await masterdata_queue.consume(self._on_masterdata)

        orders_exchange = await consume_channel.declare_exchange(
            "platform.orders", ExchangeType.TOPIC, durable=True
        )
        await consume_channel.declare_exchange(
            "platform.orders.retry", ExchangeType.TOPIC, durable=True
        )
        await consume_channel.declare_queue(
            "gateway-ws.orders.retry",
            durable=True,
            arguments={
                "x-message-ttl": 5000,
                "x-dead-letter-exchange": "platform.orders",
            },
        )
        retry_queue = await consume_channel.get_queue("gateway-ws.orders.retry")
        await retry_queue.bind(self._order_retry_exchange, routing_key="#")
        orders_queue = await consume_channel.declare_queue(
            "gateway-ws.orders", durable=True
        )
        await orders_queue.bind(orders_exchange, routing_key="point.order.#")
        await orders_queue.consume(self._on_order_event)

        gateway_exchange = await consume_channel.declare_exchange(
            "gateway.events", ExchangeType.TOPIC, durable=True
        )
        gateway_queue = await consume_channel.declare_queue(
            "fleet-sync.gateway-events", durable=True
        )
        await gateway_queue.bind(gateway_exchange, routing_key="#")
        await gateway_queue.consume(self._on_gateway_event)
        log.info("RabbitMQ consumers are ready")

    async def publish_point_event(
        self,
        *,
        event_id: UUID,
        point_id: UUID,
        event_type: str,
        occurred_at: datetime,
        received_at: datetime,
        data: dict[str, Any],
    ) -> None:
        exchange = self._events_exchange
        if exchange is None:
            raise BrokerUnavailable("RabbitMQ publisher is not ready")
        routing_key = f"point.{event_type}"
        message = Message(
            body=json.dumps(data, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
            message_id=str(event_id),
            headers={
                "point_id": str(point_id),
                "occurred_at": occurred_at.isoformat(),
                "received_at": received_at.isoformat(),
            },
            delivery_mode=DeliveryMode.PERSISTENT,
        )
        try:
            await asyncio.wait_for(
                exchange.publish(message, routing_key=routing_key, mandatory=True),
                timeout=self._settings.publish_timeout_seconds,
            )
        except Exception as error:
            raise BrokerUnavailable("RabbitMQ did not confirm point event") from error

    async def _on_masterdata(self, message: aio_pika.IncomingMessage) -> None:
        try:
            payload = json.loads(message.body)
            if not isinstance(payload, dict):
                raise InvalidMasterdata("message body must be an object")
            if not message.message_id:
                raise InvalidMasterdata("AMQP message_id is required for deduplication")
            UUID(message.message_id)
        except (json.JSONDecodeError, UnicodeDecodeError, InvalidMasterdata, ValueError) as error:
            log.error("Rejecting malformed masterdata message: %s", error)
            await message.reject(requeue=False)
            return

        try:
            if self._on_masterdata_handler is None:
                raise RuntimeError("masterdata handler is not configured")
            await self._on_masterdata_handler(message.message_id, payload)
        except InvalidMasterdata as error:
            log.error("Rejecting invalid masterdata message id=%s: %s", message.message_id, error)
            await message.reject(requeue=False)
            return
        except Exception:
            log.exception("Masterdata processing failed; message will be requeued")
            await message.nack(requeue=True)
            return
        await message.ack()

    async def _on_gateway_event(self, message: aio_pika.IncomingMessage) -> None:
        try:
            event = gateway_mq_pb2.GatewayEvent.FromString(message.body)
        except DecodeError:
            log.exception("Rejecting malformed gateway event")
            await message.reject(requeue=False)
            return

        try:
            if self._on_gateway_event_handler is None:
                raise RuntimeError("gateway event handler is not configured")
            await self._on_gateway_event_handler(event)
        except Exception:
            log.exception("Gateway event processing failed; message will be requeued")
            await message.nack(requeue=True)
            return
        await message.ack()

    async def _on_order_event(self, message: aio_pika.IncomingMessage) -> None:
        # A point that is online but does not acknowledge holds the delivery
        # for up to ORDER_EVENT_ACK_TIMEOUT_SEC. Process messages concurrently
        # so one slow point cannot stall the shared queue.
        task = asyncio.create_task(self._process_order_event(message))
        self._tasks.add(task)

        def _done(finished: asyncio.Task[None]) -> None:
            self._tasks.discard(finished)
            if finished.cancelled():
                return
            error = finished.exception()
            if error is not None:
                log.error(
                    "Order event task failed message=%s",
                    message.message_id,
                    exc_info=(type(error), error, error.__traceback__),
                )

        task.add_done_callback(_done)

    async def _process_order_event(self, message: aio_pika.IncomingMessage) -> None:
        try:
            body = json.loads(message.body)
            point_id = str(body.get("point_id", "")) if isinstance(body, dict) else ""
        except (json.JSONDecodeError, UnicodeDecodeError):
            point_id = ""
        if point_id:
            lock = self._point_locks.setdefault(point_id, asyncio.Lock())
            async with lock:
                await self._deliver_order_event(message)
            return
        await self._deliver_order_event(message)

    async def _deliver_order_event(self, message: aio_pika.IncomingMessage) -> None:
        if self._on_order_handler is None:
            await message.nack(requeue=True)
            return
        try:
            payload = json.loads(message.body)
            if not isinstance(payload, dict):
                raise TypeError("order event body must be an object")
            if not message.message_id:
                raise ValueError("order event message_id is required")
            point_id = str(payload.get("point_id", ""))
            if not point_id:
                raise ValueError("order event point_id is required")
            event_type = message.routing_key.removeprefix("point.")
            delivered = await self._on_order_handler(
                point_id,
                message.message_id,
                event_type,
                payload,
            )
        except ConnectionError:
            try:
                await self._retry_order_event(message)
            except Exception:
                log.exception(
                    "Failed to schedule offline order event retry for %s",
                    message.message_id,
                )
                await message.nack(requeue=True)
                return
            await message.ack()
            return
        except (json.JSONDecodeError, UnicodeDecodeError, TypeError, ValueError) as error:
            log.error("Rejecting malformed order event: %s", error)
            try:
                await self._publish_dead(message, "malformed order event")
            except Exception:
                log.exception(
                    "Failed to dead-letter malformed order event %s",
                    message.message_id,
                )
                await message.nack(requeue=True)
                return
            await message.ack()
            return
        except Exception:
            log.exception("Order event delivery failed; message will be requeued")
            await message.nack(requeue=True)
            return

        if not delivered:
            try:
                await self._retry_order_event(message)
            except Exception:
                # The message stays unacknowledged, so the broker redelivers
                # it after the channel is restored.
                log.exception(
                    "Failed to schedule order event retry for %s",
                    message.message_id,
                )
                await message.nack(requeue=True)
                return
        await message.ack()

    async def _retry_order_event(self, message: aio_pika.IncomingMessage) -> None:
        exchange = self._order_retry_exchange
        if exchange is None:
            raise BrokerUnavailable("RabbitMQ order retry exchange is not ready")
        headers = dict(message.headers or {})
        attempts = int(headers.get("x-order-attempt", 0)) + 1
        if attempts > ORDER_EVENT_MAX_ATTEMPTS:
            log.error(
                "order event %s exceeded %d delivery attempts",
                message.message_id,
                ORDER_EVENT_MAX_ATTEMPTS,
            )
            await self._publish_dead(message, "delivery attempts exhausted")
            return
        await exchange.publish(
            Message(
                body=message.body,
                content_type=message.content_type or "application/json",
                message_id=message.message_id,
                headers={**headers, "x-order-attempt": attempts},
                delivery_mode=DeliveryMode.PERSISTENT,
            ),
            routing_key=message.routing_key,
        )

    async def _publish_dead(
        self,
        message: aio_pika.IncomingMessage,
        reason: str,
    ) -> None:
        exchange = self._dead_exchange
        if exchange is None:
            raise BrokerUnavailable("RabbitMQ dead-letter exchange is not ready")
        await exchange.publish(
            Message(
                body=message.body,
                content_type=message.content_type or "application/json",
                message_id=message.message_id,
                headers={
                    **dict(message.headers or {}),
                    "x-dead-reason": reason,
                },
                delivery_mode=DeliveryMode.PERSISTENT,
            ),
            routing_key=message.routing_key or "order-event.failed",
        )
