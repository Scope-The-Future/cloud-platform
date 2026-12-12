"""RabbitMQ-мост gateway-ws. Тела сообщений — Protobuf (proto/gateway_mq.proto).

ВАЖНО: топология — ПРЕДЛОЖЕНИЕ (в документах её нет). Подробно — fleet_sync_events.md, п. 5 и 7.
Имена настраиваются через env.

Fleet Sync -> шлюз   exchange fleet.notify (direct), ключ "notify", очередь gateway.notify; тело Notice
Шлюз -> Fleet Sync   exchange gateway.events (topic), очередь fleet-sync.gateway-events (bind "#"),
                     тело GatewayEvent; ключи: point.online | point.offline | point.outbox_ready |
                     notice.delivered | notice.failed | gateway.started

Недоставленное хранит Fleet Sync, не шлюз: если точки нет на связи, шлюз подтверждает сообщение и
публикует notice.failed (FAIL_REASON_OFFLINE). Доставка at-least-once: точка дедуплицирует по notice_id.
"""
import asyncio
import contextlib
import logging
import os
import time
from collections.abc import Awaitable, Callable

import aio_pika
from aio_pika import DeliveryMode, ExchangeType, Message
from google.protobuf.message import DecodeError

from . import gateway_mq_pb2 as mq_pb

log = logging.getLogger("gateway-mq")

HOST = os.getenv("RABBITMQ_HOST", "")          # пусто = RabbitMQ выключен
PORT = int(os.getenv("RABBITMQ_PORT", "5672"))
USER = os.getenv("RABBITMQ_USER", "")
PASSWORD = os.getenv("RABBITMQ_PASSWORD", "")
VHOST = os.getenv("RABBITMQ_VHOST", "/")       # параметры раздельно: без URL-кодирования vhost и пароля

NOTIFY_EXCHANGE = os.getenv("MQ_NOTIFY_EXCHANGE", "fleet.notify")
NOTIFY_QUEUE = os.getenv("MQ_NOTIFY_QUEUE", "gateway.notify")
NOTIFY_KEY = os.getenv("MQ_NOTIFY_KEY", "notify")
EVENTS_EXCHANGE = os.getenv("MQ_EVENTS_EXCHANGE", "gateway.events")
EVENTS_QUEUE = os.getenv("MQ_EVENTS_QUEUE", "fleet-sync.gateway-events")
PREFETCH = int(os.getenv("MQ_PREFETCH", "50"))
PUBLISH_TIMEOUT_SEC = float(os.getenv("MQ_PUBLISH_TIMEOUT_SEC", "3"))

CONTENT_TYPE = "application/x-protobuf"
EVENT_TYPE_NAME = "restaurant.gateway.v1.GatewayEvent"

REASONS = {
    "offline": mq_pb.FAIL_REASON_OFFLINE,
    "send_failed": mq_pb.FAIL_REASON_SEND_FAILED,
    "internal_error": mq_pb.FAIL_REASON_INTERNAL_ERROR,
}

# (point_id, kind, version, notice_id) -> {"delivered": bool, "reason"?: str}
DeliverFn = Callable[[str, str, int | None, str], Awaitable[dict]]


def routing_key(ev: "mq_pb.GatewayEvent") -> str:
    kind = ev.WhichOneof("event")
    if kind == "notice_result":
        return "notice.delivered" if ev.notice_result.delivered else "notice.failed"
    return {"point_online": "point.online", "point_offline": "point.offline",
            "point_outbox_ready": "point.outbox_ready",
            "gateway_started": "gateway.started"}.get(kind or "", "unknown")


class Mq:
    def __init__(self, deliver: DeliverFn, gateway_id: str):
        self.enabled = bool(HOST)
        self._deliver = deliver
        self._gateway_id = gateway_id
        self._events_ex = None

    @property
    def status(self) -> str:
        if not self.enabled:
            return "off"
        return "connected" if self._events_ex is not None else "connecting"

    def _new_event(self) -> "mq_pb.GatewayEvent":
        return mq_pb.GatewayEvent(gateway_id=self._gateway_id, ts_unix_ms=int(time.time() * 1000))

    # ---------- жизненный цикл ----------
    async def run(self) -> None:
        """Первое подключение с повторами (шлюз не падает, если RabbitMQ ещё не поднялся);
        дальнейшие обрывы переживает connect_robust, восстанавливая очереди и consumer."""
        delay = 1.0
        while True:
            conn = None
            try:
                conn = await aio_pika.connect_robust(
                    host=HOST, port=PORT, login=USER or "guest", password=PASSWORD or "guest",
                    virtualhost=VHOST, client_properties={"connection_name": "gateway-ws"})
                await self._setup(conn)
                log.info("rabbitmq connected host=%s vhost=%s", HOST, VHOST)
                delay = 1.0
                started = self._new_event()
                started.gateway_started.SetInParent()
                await self.publish_event(started)
                await asyncio.Event().wait()   # живём до отмены задачи
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("rabbitmq: %s; повтор через %.0f с", e, delay)
            finally:
                self._events_ex = None
                if conn is not None:
                    with contextlib.suppress(Exception):
                        await conn.close()
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30.0)

    async def _setup(self, conn) -> None:
        ch = await conn.channel()          # publisher confirms включены по умолчанию
        await ch.set_qos(prefetch_count=PREFETCH)

        events_ex = await ch.declare_exchange(EVENTS_EXCHANGE, ExchangeType.TOPIC, durable=True)
        events_q = await ch.declare_queue(EVENTS_QUEUE, durable=True)
        await events_q.bind(events_ex, routing_key="#")

        notify_ex = await ch.declare_exchange(NOTIFY_EXCHANGE, ExchangeType.DIRECT, durable=True)
        notify_q = await ch.declare_queue(NOTIFY_QUEUE, durable=True)
        await notify_q.bind(notify_ex, routing_key=NOTIFY_KEY)
        await notify_q.consume(self._on_notify)

        self._events_ex = events_ex

    # ---------- шлюз -> Fleet Sync ----------
    async def publish_event(self, ev: "mq_pb.GatewayEvent") -> bool:
        """True — брокер принял сообщение. False — вызывающий уходит на запасной путь (HTTP-хук)."""
        ex = self._events_ex
        if ex is None:
            return False
        try:
            await asyncio.wait_for(
                ex.publish(
                    Message(ev.SerializeToString(), content_type=CONTENT_TYPE, type=EVENT_TYPE_NAME,
                            delivery_mode=DeliveryMode.PERSISTENT),
                    routing_key=routing_key(ev)),
                PUBLISH_TIMEOUT_SEC)
            return True
        except Exception as e:
            log.warning("publish %s failed: %s", routing_key(ev), e)
            return False

    # ---------- Fleet Sync -> шлюз ----------
    async def _on_notify(self, message) -> None:
        # Malformed notices are discarded; failed result publishes requeue the notice.
        async with message.process(requeue=True):
            try:
                notice = mq_pb.Notice.FromString(message.body)
                if not (notice.point_id and notice.kind and notice.notice_id):
                    raise ValueError("пустые обязательные поля")
            except (DecodeError, ValueError, TypeError):
                log.error("notify: битое сообщение отброшено: %r", bytes(message.body[:100]))
                return
            version = notice.version if notice.HasField("version") else None

            try:
                result = await self._deliver(notice.point_id, notice.kind, version, notice.notice_id)
            except Exception:
                log.exception("notify: ошибка доставки notice_id=%s", notice.notice_id)
                result = {"delivered": False, "reason": "internal_error"}

            ev = self._new_event()
            r = ev.notice_result
            r.point_id, r.notice_id, r.kind = notice.point_id, notice.notice_id, notice.kind
            if version is not None:
                r.version = version
            r.delivered = bool(result.get("delivered"))
            if not r.delivered:
                r.reason = REASONS.get(result.get("reason") or "", mq_pb.FAIL_REASON_UNSPECIFIED)
            if not await self.publish_event(ev):
                raise RuntimeError(
                    f"could not publish notice result for notice_id={notice.notice_id}"
                )
