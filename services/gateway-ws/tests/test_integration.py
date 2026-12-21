"""Интеграционные тесты gateway-ws на реальных PostgreSQL и RabbitMQ.

Тесты поднимают контейнеры `postgres:16-alpine` и `rabbitmq:4-management`,
прогоняют Alembic-миграцию и проверяют оба потока данных:

* точка -> `OutboxBatch` -> `inbox_events` -> `platform.events` (JSON);
* `platform.masterdata` -> `point_updates` -> WS-отправитель -> ACK -> `acked_at`.

Отдельно проверяется потеря брокера при публикации: событие остаётся
неопубликованным (`published_at IS NULL`), API отдаёт `503 broker_unavailable`,
а reconciler публикует его после восстановления соединения.

Требуется Docker. Запуск:

    pip install -r requirements-test.txt
    python -m unittest tests.test_integration -v

Без Docker или testcontainers тесты помечаются как skipped.
"""
import asyncio
import contextlib
import json
import os
import sys
import time
import unittest
from datetime import datetime, timezone
from ipaddress import ip_address, ip_network
from pathlib import Path
from uuid import UUID, uuid4

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import asyncpg
import httpx
import pydantic
from alembic import command
from alembic.config import Config
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

try:
    from testcontainers.core.container import DockerContainer
except ModuleNotFoundError:  # интеграционные тесты необязательны для разработки
    DockerContainer = None

try:
    import aio_pika
    from aio_pika import DeliveryMode, ExchangeType, Message

    AIO_PIKA_AVAILABLE = hasattr(aio_pika, "connect_robust")
except Exception:  # tests.test_offline подменяет aio_pika заглушкой
    aio_pika = None
    DeliveryMode = ExchangeType = Message = None
    AIO_PIKA_AVAILABLE = False

# unittest discover импортирует тестовые модули в одном процессе; tests/test_offline.py
# подменяет pydantic/httpx/aio_pika заглушками. В таком окружении интеграционный
# тест запускать нельзя — корректно его пропускаем.
if not (
    AIO_PIKA_AVAILABLE
    and hasattr(pydantic.BaseModel, "model_validate")
    and hasattr(httpx, "Client")
):
    raise unittest.SkipTest(
        "интеграционные тесты требуют настоящих зависимостей и запускаются "
        "отдельно: python -m unittest tests.test_integration -v"
    )

from app.api.schemas import (
    OutboxEventRequest,
    OutboxRequest,
    PointProvisionRequest,
)
from app.core.errors import ApiError
from app.core.service import FleetSyncService
from app.core.settings import Settings
from app.db.models import InboxEvent, MasterdataMessage, PointUpdate
from app.infrastructure.rabbitmq import RabbitMQ
from app.infrastructure.repositories import PointRepository

POSTGRES_IMAGE = "postgres:16-alpine"
RABBITMQ_IMAGE = "rabbitmq:4-management"
RABBITMQ_USER = "app"
RABBITMQ_PASSWORD = "apppass"
STARTUP_TIMEOUT_SECONDS = 90


def _migrate(database_url: str) -> None:
    """Run Alembic in a worker thread: migrations/env.py calls asyncio.run itself."""
    os.environ["DATABASE_URL"] = database_url
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(config, "head")


@unittest.skipUnless(
    DockerContainer is not None,
    "нужен testcontainers: pip install -r requirements-test.txt",
)
class FleetSyncIntegrationTests(unittest.IsolatedAsyncioTestCase):
    """Сквозные проверки глобальной стороны канала синхронизации."""

    postgres: "DockerContainer | None" = None
    rabbitmq: "DockerContainer | None" = None

    @classmethod
    def setUpClass(cls) -> None:
        try:
            cls.postgres = (
                DockerContainer(POSTGRES_IMAGE)
                .with_env("POSTGRES_PASSWORD", "postgres")
                .with_env("POSTGRES_DB", "gateway_it")
                .with_exposed_ports(5432)
            )
            cls.postgres.start()
            cls.rabbitmq = (
                DockerContainer(RABBITMQ_IMAGE)
                .with_env("RABBITMQ_DEFAULT_USER", RABBITMQ_USER)
                .with_env("RABBITMQ_DEFAULT_PASS", RABBITMQ_PASSWORD)
                .with_exposed_ports(5672)
            )
            cls.rabbitmq.start()
        except Exception as error:  # нет Docker, образ не скачался и т.п.
            cls._stop_containers()
            raise unittest.SkipTest(f"не удалось поднять контейнеры: {error}") from error

        cls.database_url = (
            "postgresql+asyncpg://postgres:postgres@"
            f"{cls.postgres.get_container_host_ip()}:"
            f"{cls.postgres.get_exposed_port(5432)}/gateway_it"
        )
        cls.rabbitmq_host = cls.rabbitmq.get_container_host_ip()
        cls.rabbitmq_port = int(cls.rabbitmq.get_exposed_port(5672))
        try:
            asyncio.run(cls._wait_for_containers())
            asyncio.run(asyncio.to_thread(_migrate, cls.database_url))
        except Exception as error:
            cls._stop_containers()
            raise unittest.SkipTest(f"контейнеры не готовы: {error}") from error

    @classmethod
    def tearDownClass(cls) -> None:
        cls._stop_containers()

    @classmethod
    def _stop_containers(cls) -> None:
        for attribute in ("rabbitmq", "postgres"):
            container = getattr(cls, attribute, None)
            setattr(cls, attribute, None)
            if container is not None:
                with contextlib.suppress(Exception):
                    container.stop()

    @classmethod
    async def _wait_for_containers(cls) -> None:
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            try:
                connection = await asyncpg.connect(
                    host=cls.postgres.get_container_host_ip(),
                    port=cls.postgres.get_exposed_port(5432),
                    user="postgres",
                    password="postgres",
                    database="gateway_it",
                )
                await connection.close()
                break
            except Exception:
                await asyncio.sleep(0.5)
        else:
            raise TimeoutError("PostgreSQL не поднялся")

        while time.monotonic() < deadline:
            try:
                connection = await aio_pika.connect_robust(
                    host=cls.rabbitmq_host,
                    port=cls.rabbitmq_port,
                    login=RABBITMQ_USER,
                    password=RABBITMQ_PASSWORD,
                )
                await connection.close()
                break
            except Exception:
                await asyncio.sleep(0.5)
        else:
            raise TimeoutError("RabbitMQ не поднялся")

    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine(self.database_url, pool_pre_ping=True)
        self.sessions = async_sessionmaker(
            self.engine, expire_on_commit=False, class_=AsyncSession
        )
        self.tool_connection = await aio_pika.connect_robust(
            host=self.rabbitmq_host,
            port=self.rabbitmq_port,
            login=RABBITMQ_USER,
            password=RABBITMQ_PASSWORD,
        )
        self.tool_channel = await self.tool_connection.channel()
        await self._purge("fleet-sync.masterdata")
        await self._purge("fleet-sync.gateway-events")

        async with self.engine.begin() as connection:
            await connection.execute(
                text(
                    "TRUNCATE point_updates, masterdata_messages, "
                    "inbox_events, points CASCADE"
                )
            )

        self.settings = Settings(
            database_url=self.database_url,
            rabbitmq_host=self.rabbitmq_host,
            rabbitmq_port=self.rabbitmq_port,
            rabbitmq_user=RABBITMQ_USER,
            rabbitmq_password=RABBITMQ_PASSWORD,
            rabbitmq_vhost="/",
            internal_token="integration-internal",
            push_secret="integration-push-secret-32-bytes!!",
            allowed_point_nets=(ip_network("10.8.0.0/24"),),
            gateway_urls={},
            dev_mode=False,
            max_outbox_events=100,
            retention_days=30,
            worker_interval_seconds=0.05,
            gateway_reconcile_interval_seconds=30.0,
            publish_timeout_seconds=2.0,
        )
        self.sent_updates: list[tuple[UUID, list[PointUpdate]]] = []

        async def update_sender(
            point_id: UUID, updates: list[PointUpdate]
        ) -> dict[int, tuple[str, str | None]]:
            self.sent_updates.append((point_id, list(updates)))
            return {update.update_id: ("applied", None) for update in updates}

        self.http = httpx.AsyncClient()
        self.rabbit = RabbitMQ(self.settings)
        self.service = FleetSyncService(
            self.settings,
            self.sessions,
            self.rabbit,
            self.http,
            update_sender,
        )
        self.rabbit.set_handlers(
            self.service.ingest_masterdata,
            self.service.handle_gateway_event,
        )
        await self.rabbit.connect()

        self.events_exchange = await self.tool_channel.declare_exchange(
            "platform.events", ExchangeType.TOPIC, durable=True
        )
        self.events_queue = await self.tool_channel.declare_queue(
            "", exclusive=True, auto_delete=True
        )
        await self.events_queue.bind(self.events_exchange, routing_key="#")

        self.point_id = uuid4()
        provisioned = await self.service.provision_point(
            PointProvisionRequest(
                point_id=self.point_id,
                vpn_ip="10.8.0.15",
                gateway_id="gateway-1",
            )
        )
        self.point_token = provisioned.point_token

    async def asyncTearDown(self) -> None:
        await self.tool_connection.close()
        await self.rabbit.close()
        await self.http.aclose()
        await self.engine.dispose()

    # ---------- helpers ----------

    async def _purge(self, queue_name: str) -> None:
        # Объявляем очереди с теми же аргументами, что и FleetSyncService,
        # чтобы passive-declare не закрывал канал при первом запуске.
        arguments = None
        if queue_name == "fleet-sync.masterdata":
            await self.tool_channel.declare_exchange(
                "platform.dead", ExchangeType.TOPIC, durable=True
            )
            arguments = {"x-dead-letter-exchange": "platform.dead"}
        queue = await self.tool_channel.declare_queue(
            queue_name, durable=True, arguments=arguments
        )
        await queue.purge()

    def _outbox_request(
        self,
        event_id: UUID,
        *,
        event_type: str = "order.created",
        data: dict | None = None,
    ) -> OutboxRequest:
        return OutboxRequest(
            point_id=self.point_id,
            events=[
                OutboxEventRequest(
                    event_id=event_id,
                    type=event_type,
                    occurred_at=datetime.now(timezone.utc),
                    data=data if data is not None else {"order_id": 42},
                )
            ],
        )

    async def _receive(self, request: OutboxRequest):
        return await self.service.receive_outbox(
            request,
            f"Bearer {self.point_token}",
            ip_address("10.8.0.15"),
        )

    async def _publish_masterdata(
        self,
        message_id: str,
        *,
        kind: str = "master_data",
        version: int | None = 3,
        payload: dict | None = None,
        points: str | list[str] = "all",
    ) -> None:
        exchange = await self.tool_channel.declare_exchange(
            "platform.masterdata", ExchangeType.TOPIC, durable=True
        )
        body = json.dumps(
            {
                "kind": kind,
                "version": version,
                "points": points,
                "payload": payload if payload is not None else {"menu": ["soup"]},
            }
        ).encode("utf-8")
        await exchange.publish(
            Message(
                body=body,
                content_type="application/json",
                message_id=message_id,
                delivery_mode=DeliveryMode.PERSISTENT,
            ),
            routing_key=f"masterdata.{kind}",
        )

    async def _set_online(self) -> None:
        async with self.sessions() as session, session.begin():
            await PointRepository(session).set_presence(
                self.point_id,
                "gateway-1",
                online=True,
                seen_at=datetime.now(timezone.utc),
            )

    async def _wait_for(self, check, description: str, timeout: float = 10.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            result = await check()
            if result:
                return result
            await asyncio.sleep(0.05)
        self.fail(f"не дождались: {description}")

    async def _point_updates(self) -> list[PointUpdate]:
        async with self.sessions() as session:
            return list(
                (
                    await session.execute(
                        select(PointUpdate).order_by(PointUpdate.update_id)
                    )
                ).scalars()
            )

    async def _inbox_event(self, event_id: UUID) -> InboxEvent | None:
        async with self.sessions() as session:
            return await session.get(InboxEvent, event_id)

    async def _cancel(self, task: asyncio.Task) -> None:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    # ---------- tests ----------

    async def test_outbox_event_is_published_to_platform_events(self) -> None:
        event_id = uuid4()

        results = await self._receive(self._outbox_request(event_id))

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].event_id, event_id)
        self.assertEqual(results[0].status, "accepted")

        message = await self.events_queue.get(no_ack=True, fail=False, timeout=5)
        self.assertIsNotNone(message)
        assert message is not None
        self.assertEqual(message.routing_key, "point.order.created")
        self.assertEqual(message.message_id, str(event_id))
        self.assertEqual(json.loads(message.body), {"order_id": 42})
        self.assertEqual(message.headers["point_id"], str(self.point_id))

        stored = await self._wait_for(
            lambda: self._inbox_event(event_id),
            "событие сохранено в inbox_events",
        )
        self.assertIsNotNone(stored.published_at)

    async def test_duplicate_outbox_event_is_not_published_twice(self) -> None:
        event_id = uuid4()
        request = self._outbox_request(event_id)

        first = await self._receive(request)
        second = await self._receive(request)

        self.assertEqual(first[0].status, "accepted")
        self.assertEqual(second[0].status, "duplicate")
        message = await self.events_queue.get(no_ack=True, fail=False, timeout=5)
        self.assertIsNotNone(message)
        self.assertIsNone(
            await self.events_queue.get(no_ack=True, fail=False, timeout=1),
            "повторный outbox не должен публиковать событие ещё раз",
        )

    async def test_masterdata_reaches_point_and_is_acked(self) -> None:
        await self._set_online()
        worker = asyncio.create_task(self.service.run_delivery_worker())
        self.addAsyncCleanup(self._cancel, worker)
        message_id = str(uuid4())

        await self._publish_masterdata(
            message_id,
            payload={"menu": ["soup", "tea"]},
        )

        updates = await self._wait_for(
            self._point_updates,
            "сообщение masterdata превратилось в point_updates",
        )
        self.assertEqual(len(updates), 1)
        update = updates[0]
        self.assertEqual(update.kind, "master_data")
        self.assertEqual(update.version, 3)
        self.assertEqual(update.priority, 10)
        self.assertEqual(update.payload, {"menu": ["soup", "tea"]})

        acked = await self._wait_for(
            lambda: self._acked(update.update_id),
            "обновление доставлено и подтверждено точкой",
        )
        self.assertTrue(acked)
        self.assertTrue(
            any(
                sent.update_id == update.update_id
                for _, batch in self.sent_updates
                for sent in batch
            ),
            "WS-отправитель должен получить обновление",
        )

    async def test_masterdata_message_is_deduplicated(self) -> None:
        message_id = str(uuid4())

        await self._publish_masterdata(message_id)
        await self._wait_for(
            self._point_updates,
            "первое masterdata-сообщение обработано",
        )
        await self._publish_masterdata(message_id)
        await asyncio.sleep(0.5)

        updates = await self._point_updates()
        self.assertEqual(len(updates), 1, "повторный message_id не должен создавать point_updates")
        async with self.sessions() as session:
            count = await session.scalar(
                select(func.count()).select_from(MasterdataMessage)
            )
        self.assertEqual(count, 1)

    async def _acked(self, update_id: int) -> bool:
        async with self.sessions() as session:
            update = await session.get(PointUpdate, update_id)
        return update is not None and update.acked_at is not None

    async def test_outbox_survives_broker_outage_and_is_retried(self) -> None:
        event_id = uuid4()
        await self.rabbit.close()

        with self.assertRaises(ApiError) as raised:
            await self._receive(self._outbox_request(event_id))
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.error_code, "broker_unavailable")

        stored = await self._inbox_event(event_id)
        self.assertIsNotNone(stored, "событие должно остаться в inbox_events")
        assert stored is not None
        self.assertIsNone(
            stored.published_at,
            "при недоступном брокере published_at не выставляется",
        )

        await self.rabbit.connect()
        await self.service.publish_unpublished_events()

        message = await self.events_queue.get(no_ack=True, fail=False, timeout=5)
        self.assertIsNotNone(message, "reconciler должен опубликовать событие после восстановления")
        assert message is not None
        self.assertEqual(message.message_id, str(event_id))
        retried = await self._wait_for(
            lambda: self._published(event_id),
            "published_at выставлен после восстановления брокера",
        )
        self.assertTrue(retried)

    async def _published(self, event_id: UUID) -> bool:
        stored = await self._inbox_event(event_id)
        return stored is not None and stored.published_at is not None


if __name__ == "__main__":
    unittest.main()
