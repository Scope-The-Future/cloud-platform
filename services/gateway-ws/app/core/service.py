import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from ipaddress import IPv4Address, IPv6Address
from typing import Any
from uuid import UUID

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.schemas import (
    OutboxEventRequest,
    OutboxRequest,
    OutboxResult,
    PointProvisionRequest,
    PointProvisionResponse,
)
from app.core.errors import ApiError, BrokerUnavailable, InvalidMasterdata
from app.core.security import (
    create_point_token,
    create_push_token,
    hash_point_token,
    ip_is_allowed,
    source_is_allowed,
    token_matches,
)
from app.core.settings import Settings
from app.db.models import Point, PointUpdate
from app.infrastructure.rabbitmq import RabbitMQ
from app.infrastructure.repositories import (
    OutboxRepository,
    PointRepository,
    PointUpdateRepository,
)
from app import gateway_mq_pb2

log = logging.getLogger("fleet-sync")
EVENT_TYPE_PATTERN = re.compile(r"[a-zA-Z0-9]+(?:[._-][a-zA-Z0-9]+)*\Z")
DELIVERY_LEASE_SECONDS = 60


class FleetSyncService:
    def __init__(
        self,
        settings: Settings,
        sessions: async_sessionmaker[AsyncSession],
        rabbitmq: RabbitMQ,
        http: httpx.AsyncClient,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._rabbitmq = rabbitmq
        self._http = http
        self._delivery_wakeup = asyncio.Event()

    async def provision_point(
        self, request: PointProvisionRequest
    ) -> PointProvisionResponse:
        if not ip_is_allowed(request.vpn_ip, self._settings):
            raise ApiError(
                400,
                "point_ip_not_allowed",
                "vpn_ip must belong to an allowed point network",
            )
        point_token = create_point_token()
        point = Point(
            point_id=request.point_id,
            status="active",
            point_token_hash=hash_point_token(point_token),
            vpn_ip=str(request.vpn_ip),
            gateway_id=request.gateway_id,
            is_online=False,
        )
        try:
            async with self._sessions() as session, session.begin():
                await PointRepository(session).add(point)
        except IntegrityError as error:
            raise ApiError(409, "point_already_exists", "точка уже зарегистрирована") from error
        return PointProvisionResponse(
            point_id=request.point_id,
            point_token=point_token,
            push_token=create_push_token(self._settings.push_secret, request.point_id),
        )

    async def receive_outbox(
        self,
        request: OutboxRequest,
        authorization: str | None,
        source_ip: IPv4Address | IPv6Address | None,
    ) -> list[OutboxResult]:
        if not source_is_allowed(source_ip, self._settings):
            raise ApiError(403, "source_not_allowed", "вызов не из разрешённой VPN-подсети")
        token = self._bearer_token(authorization)
        if token is None:
            raise ApiError(401, "token_invalid", "токен отсутствует или некорректен")

        async with self._sessions() as session:
            point = await PointRepository(session).find_by_token_hash(hash_point_token(token))
            if point is None or not token_matches(token, point.point_token_hash):
                raise ApiError(401, "token_invalid", "токен отсутствует или некорректен")
            if point.point_id != request.point_id:
                raise ApiError(400, "invalid_body", "point_id не совпадает с токеном")
            if point.status != "active":
                raise ApiError(409, "point_not_active", "точка не активна")

        if len(request.events) > self._settings.max_outbox_events:
            raise ApiError(413, "too_many_events", "в пакете слишком много событий")
        if any(
            current.occurred_at < previous.occurred_at
            for previous, current in zip(request.events, request.events[1:])
        ):
            raise ApiError(400, "invalid_body", "события должны идти по времени создания")

        valid_events: list[OutboxEventRequest] = []
        results_by_id: dict[UUID, OutboxResult] = {}
        for event in request.events:
            if not EVENT_TYPE_PATTERN.fullmatch(event.type):
                results_by_id[event.event_id] = OutboxResult(
                    event_id=event.event_id,
                    status="rejected",
                    error_code="invalid_event",
                )
            else:
                valid_events.append(event)

        async with self._sessions() as session, session.begin():
            point = await PointRepository(session).get(request.point_id, for_update=True)
            if point is None:
                raise ApiError(404, "point_not_found", "точка не найдена")
            if not token_matches(token, point.point_token_hash):
                raise ApiError(401, "token_invalid", "токен отсутствует или некорректен")
            if point.status != "active":
                raise ApiError(409, "point_not_active", "точка не активна")
            stored_statuses = await OutboxRepository(session).store_events(
                request.point_id, valid_events
            )

        for event, stored_status in zip(valid_events, stored_statuses):
            if stored_status == "invalid":
                results_by_id[event.event_id] = OutboxResult(
                    event_id=event.event_id,
                    status="rejected",
                    error_code="invalid_event",
                )
                continue
            if stored_status == "duplicate":
                results_by_id[event.event_id] = OutboxResult(
                    event_id=event.event_id, status="duplicate"
                )
                continue
            try:
                published = await self._publish_pending_event(event.event_id)
            except BrokerUnavailable as error:
                log.warning("Broker is unavailable while publishing event %s: %s", event.event_id, error)
                raise ApiError(
                    503, "broker_unavailable", "RabbitMQ не подтвердил публикацию"
                ) from error
            results_by_id[event.event_id] = OutboxResult(
                event_id=event.event_id,
                status="accepted" if published else "duplicate",
            )

        return [results_by_id[event.event_id] for event in request.events]

    @staticmethod
    def _bearer_token(authorization: str | None) -> str | None:
        if authorization is None:
            return None
        scheme, separator, token = authorization.partition(" ")
        if not separator or scheme.lower() != "bearer" or not token:
            return None
        return token

    async def _publish_pending_event(self, event_id: UUID) -> bool:
        async with self._sessions() as session, session.begin():
            event = await OutboxRepository(session).get_unpublished(
                event_id, for_update=True
            )
            if event is None:
                return False
            await self._rabbitmq.publish_point_event(
                event_id=event.event_id,
                point_id=event.point_id,
                event_type=event.event_type,
                occurred_at=event.occurred_at,
                received_at=event.received_at or datetime.now(timezone.utc),
                data=event.data,
            )
            event.published_at = datetime.now(timezone.utc)
            return True

    async def publish_unpublished_events(self) -> None:
        async with self._sessions() as session:
            event_ids = await OutboxRepository(session).unpublished()
        for event_id in event_ids:
            try:
                await self._publish_pending_event(event_id)
            except BrokerUnavailable:
                break

    async def ingest_masterdata(
        self, message_id: str, payload: dict[str, Any]
    ) -> None:
        kind = payload.get("kind")
        version = payload.get("version")
        points_selector = payload.get("points")
        update_payload = payload.get("payload")
        if kind not in {"rights", "master_data"}:
            raise InvalidMasterdata("kind must be rights or master_data")
        if version is not None and (type(version) is not int or version < 0):
            raise InvalidMasterdata("version must be a non-negative integer or null")
        if not isinstance(update_payload, dict):
            raise InvalidMasterdata("payload must be an object")

        requested_ids: list[UUID] | None
        if points_selector == "all":
            requested_ids = None
        elif isinstance(points_selector, list) and points_selector:
            try:
                requested_ids = [UUID(str(point_id)) for point_id in points_selector]
            except (TypeError, ValueError) as error:
                raise InvalidMasterdata("points must contain UUIDs") from error
        else:
            raise InvalidMasterdata("points must be 'all' or a non-empty UUID list")

        priority = 0 if kind == "rights" else 10
        async with self._sessions() as session, session.begin():
            point_repository = PointRepository(session)
            point_ids = await point_repository.active_ids(requested_ids)
            inserted = await PointUpdateRepository(session).record_masterdata_message(
                message_id=message_id,
                kind=kind,
                version=version,
                payload=update_payload,
                point_ids=point_ids,
                priority=priority,
            )
        if inserted:
            self._delivery_wakeup.set()

    async def handle_gateway_event(self, event: gateway_mq_pb2.GatewayEvent) -> None:
        event_name = event.WhichOneof("event")
        if event_name is None:
            log.warning("Ignoring GatewayEvent without an event variant")
            return
        event_body = getattr(event, event_name)
        await self._apply_gateway_presence(
            gateway_id=event.gateway_id,
            event_name=event_name,
            point_id=getattr(event_body, "point_id", None),
        )

    async def handle_gateway_event_payload(self, payload: dict[str, Any]) -> None:
        gateway_id = payload.get("gateway_id")
        if not isinstance(gateway_id, str) or not gateway_id:
            raise ApiError(400, "invalid_body", "gateway_id обязателен")
        variants = {
            "point_online",
            "point_offline",
            "point_outbox_ready",
            "gateway_started",
            "notice_result",
        }
        selected = [name for name in variants if name in payload]
        if len(selected) != 1 or not isinstance(payload[selected[0]], dict):
            raise ApiError(400, "invalid_body", "ожидался один вариант GatewayEvent")
        body = payload[selected[0]]
        await self._apply_gateway_presence(
            gateway_id=gateway_id,
            event_name=selected[0],
            point_id=body.get("point_id"),
        )

    async def _apply_gateway_presence(
        self,
        *,
        gateway_id: str,
        event_name: str,
        point_id: str | None,
    ) -> None:
        now = datetime.now(timezone.utc)
        if event_name == "gateway_started":
            await self._reconcile_gateway(gateway_id, now)
            return
        if event_name == "notice_result":
            return
        if event_name not in {"point_online", "point_offline", "point_outbox_ready"}:
            log.warning("Ignoring unsupported gateway event %s", event_name)
            return
        try:
            parsed_point_id = UUID(point_id or "")
        except (AttributeError, TypeError, ValueError):
            log.warning("Ignoring gateway event with invalid point_id: %r", point_id)
            return
        online = event_name != "point_offline"
        async with self._sessions() as session, session.begin():
            updated = await PointRepository(session).set_presence(
                parsed_point_id,
                gateway_id,
                online=online,
                seen_at=now if online else None,
            )
        if not updated:
            log.warning(
                "Ignoring presence event for point=%s from unassigned gateway=%s",
                parsed_point_id,
                gateway_id,
            )
            return
        if online:
            self._delivery_wakeup.set()

    async def _reconcile_gateway(self, gateway_id: str, now: datetime) -> None:
        gateway_url = self._settings.gateway_urls.get(gateway_id)
        if gateway_url is None:
            log.error("No URL configured for gateway_id=%s", gateway_id)
            return
        try:
            response = await self._http.get(
                f"{gateway_url.rstrip('/')}/internal/connections",
                headers={"X-Internal-Token": self._settings.internal_token},
            )
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict):
                raise ValueError("gateway connections response must be an object")
            raw_online_ids = body.get("points")
            if not isinstance(raw_online_ids, list):
                raise ValueError("gateway connections response must contain a points array")
            online_ids: set[UUID] = set()
            for raw_point_id in raw_online_ids:
                try:
                    online_ids.add(UUID(raw_point_id))
                except (AttributeError, TypeError, ValueError):
                    log.warning(
                        "Ignoring non-UUID point id from gateway %s: %r",
                        gateway_id,
                        raw_point_id,
                    )
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            log.warning("Could not reconcile gateway %s: %s", gateway_id, error)
            raise

        async with self._sessions() as session, session.begin():
            await PointRepository(session).set_gateway_presence(
                gateway_id, online_ids, now
            )
        self._delivery_wakeup.set()

    async def run_gateway_reconciler(self) -> None:
        while True:
            for gateway_id in self._settings.gateway_urls:
                try:
                    await self._reconcile_gateway(
                        gateway_id, datetime.now(timezone.utc)
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    log.exception(
                        "Periodic connection reconciliation failed for gateway %s",
                        gateway_id,
                    )
            await asyncio.sleep(
                self._settings.gateway_reconcile_interval_seconds
            )

    async def run_delivery_worker(self) -> None:
        while True:
            self._delivery_wakeup.clear()
            try:
                await self._process_due_deliveries()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Delivery worker iteration failed")
            try:
                await asyncio.wait_for(
                    self._delivery_wakeup.wait(),
                    timeout=self._settings.worker_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass

    async def _process_due_deliveries(self) -> None:
        now = datetime.now(timezone.utc)
        async with self._sessions() as session:
            point_ids = await PointRepository(session).due_point_ids(now)
        for point_id in point_ids:
            await self._deliver_for_point(point_id)

    async def _deliver_for_point(self, point_id: UUID) -> None:
        now = datetime.now(timezone.utc)
        lease_until = now + timedelta(seconds=DELIVERY_LEASE_SECONDS)
        async with self._sessions() as session, session.begin():
            claimed = await PointRepository(session).claim_delivery(
                point_id, now, lease_until
            )
        if not claimed:
            return

        try:
            async with self._sessions() as session:
                point = await PointRepository(session).get(point_id)
                update_repository = PointUpdateRepository(session)
                pending_rights = await update_repository.pending_for_point(
                    point_id, priority=0
                )
                now = datetime.now(timezone.utc)
                due_rights = []
                for update in pending_rights:
                    if update.next_attempt_at > now:
                        break
                    due_rights.append(update)
                updates = due_rights
                if not pending_rights:
                    pending_masterdata = await update_repository.pending_for_point(
                        point_id, priority=10
                    )
                    for update in pending_masterdata:
                        if update.next_attempt_at > now:
                            break
                        updates.append(update)
            if point is None or not updates:
                return
            await self._send_updates(point, updates)
        finally:
            async with self._sessions() as session, session.begin():
                await PointRepository(session).release_delivery(point_id)

    async def _send_updates(self, point: Point, updates: list[PointUpdate]) -> None:
        update_ids = [update.update_id for update in updates]
        now = datetime.now(timezone.utc)
        url_host = f"[{point.vpn_ip}]" if ":" in point.vpn_ip else point.vpn_ip
        url = (
            f"{self._settings.point_sync_scheme}://{url_host}:"
            f"{self._settings.point_sync_port}{self._settings.point_sync_path}"
        )
        body = {
            "point_id": str(point.point_id),
            "updates": [
                {
                    "update_id": update.update_id,
                    "kind": update.kind,
                    "version": update.version,
                    "priority": update.priority,
                    "created_at": update.created_at.isoformat(),
                    "payload": update.payload,
                }
                for update in updates
            ],
        }
        try:
            response = await self._http.post(
                url,
                json=body,
                headers={
                    "Authorization": "Bearer "
                    + create_push_token(self._settings.push_secret, point.point_id)
                },
                timeout=10.0,
            )
            response.raise_for_status()
            response_body = response.json()
            if not isinstance(response_body, dict):
                raise ValueError("point response must be an object")
            result_rows = response_body.get("results")
            if not isinstance(result_rows, list):
                raise ValueError("point response must contain a results array")
            results: dict[int, tuple[str, str | None]] = {}
            for row in result_rows:
                if not isinstance(row, dict):
                    raise ValueError("point result must be an object")
                update_id = row.get("update_id")
                status = row.get("status")
                if type(update_id) is not int or status not in {
                    "applied",
                    "duplicate",
                    "rejected",
                    "skipped",
                }:
                    raise ValueError("point result has invalid update_id or status")
                error_code = row.get("error_code")
                if error_code is not None and not isinstance(error_code, str):
                    raise ValueError("point error_code must be a string or null")
                results[update_id] = (status, error_code)
            if len(results) != len(result_rows) or set(results) != set(update_ids):
                raise ValueError("point response does not contain every update result")
        except httpx.HTTPStatusError as error:
            status_code = error.response.status_code
            permanent = 400 <= status_code < 500 and status_code not in {408, 429}
            await self._record_delivery_failure(
                update_ids,
                now,
                str(error),
                permanent=permanent,
            )
            return
        except (httpx.HTTPError, ValueError) as error:
            await self._record_delivery_failure(
                update_ids,
                now,
                str(error),
                permanent=False,
            )
            return

        async with self._sessions() as session, session.begin():
            await PointUpdateRepository(session).apply_delivery_results(results, now)

    async def _record_delivery_failure(
        self,
        update_ids: list[int],
        now: datetime,
        error: str,
        *,
        permanent: bool,
    ) -> None:
        async with self._sessions() as session, session.begin():
            await PointUpdateRepository(session).record_delivery_failure(
                update_ids, now, error, permanent=permanent
            )
        if permanent:
            log.error("Point rejected update batch %s: %s", update_ids, error)
        else:
            log.warning("Point update batch %s will be retried: %s", update_ids, error)

    async def run_outbox_reconciler(self) -> None:
        while True:
            try:
                await self.publish_unpublished_events()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Outbox publisher iteration failed")
            await asyncio.sleep(self._settings.worker_interval_seconds)

    async def run_retention_cleanup(self) -> None:
        while True:
            cutoff = datetime.now(timezone.utc) - timedelta(
                days=self._settings.retention_days
            )
            try:
                async with self._sessions() as session, session.begin():
                    await PointUpdateRepository(session).clean_expired(cutoff)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Retention cleanup failed")
            await asyncio.sleep(3600)
