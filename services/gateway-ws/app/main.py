"""WS-шлюз gateway-ws. Point-to-cloud sync uses binary Protobuf WebSocket frames.

Состояние — реестр point_id -> соединение (MVP: одна реплика, uvicorn --workers 1).
Недоставленное хранит Fleet Sync, не шлюз.
"""
import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import socket
import time
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from ipaddress import ip_address
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from fastapi import (Depends, FastAPI, Header, HTTPException, WebSocket,
                     WebSocketDisconnect)
from fastapi.responses import JSONResponse
from google.protobuf.json_format import MessageToDict, ParseDict
from google.protobuf.message import DecodeError
from pydantic import BaseModel, Field, ValidationError

from . import gateway_mq_pb2 as mq_pb
from . import gateway_ws_pb2 as ws_pb
from .api.schemas import OutboxEventRequest, OutboxRequest
from .api.routes import router as fleet_router
from .core.errors import ApiError, PermanentDeliveryError, PointBusinessError
from .core.service import FleetSyncService
from .core.settings import Settings
from .db.database import dispose_database, engine, session_factory
from .db.models import PointUpdate
from .infrastructure.rabbitmq import RabbitMQ
from .infrastructure.repositories import PointRepository
from .infrastructure.menu_images import (
    ImageUploadConfig,
    ImageUploadManager,
    UploadError,
    UploadSession,
)
from .mq import Mq

# ---------- конфигурация ----------
HEARTBEAT_SEC = int(os.getenv("HEARTBEAT_SEC", "30"))
MISSED_PINGS = int(os.getenv("MISSED_PINGS", "3"))          # сколько интервалов тишины терпим
HELLO_TIMEOUT_SEC = float(os.getenv("HELLO_TIMEOUT_SEC", "10"))
SEND_TIMEOUT_SEC = float(os.getenv("SEND_TIMEOUT_SEC", "5"))
DEV_MODE = os.getenv("DEV_MODE", "0") == "1"                 # по умолчанию ВЫКЛ
TOKENS: dict[str, str] = json.loads(os.getenv("TOKENS_JSON") or "{}")
# point_id -> sha256(token) в hex. Потом — из Fleet Sync (см. get_token_hash).
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "")             # секрет для /internal/* и вызовов в Fleet Sync
FLEET_SYNC_URL = os.getenv("FLEET_SYNC_URL", "").rstrip("/")
FLEET_EVENTS_PATH = os.getenv("FLEET_EVENTS_PATH", "/internal/gateway/events")  # запасной HTTP-путь, сверить
ORDER_SERVICE_URL = os.getenv("ORDER_SERVICE_URL", "http://localhost:8003").rstrip("/")
MENU_SERVICE_URL = os.getenv("MENU_SERVICE_URL", "http://localhost:8002").rstrip("/")
MENU_SERVICE_PATH = os.getenv(
    "MENU_SERVICE_PATH", "/api/v1/points/{point_id}/menu"
)
BUSINESS_TIMEOUT_SEC = float(os.getenv("BUSINESS_TIMEOUT_SEC", "10"))
IMAGE_UPLOAD_TIMEOUT_SEC = float(os.getenv("IMAGE_UPLOAD_TIMEOUT_SEC", "60"))
ORDER_EVENT_ACK_TIMEOUT_SEC = float(
    os.getenv("ORDER_EVENT_ACK_TIMEOUT_SEC", "10")
)
ALLOWED_NETS = [ipaddress.ip_network(n.strip())
                for n in os.getenv("ALLOWED_NETS", "").split(",") if n.strip()]
# ALLOWED_NETS — подсеть VPN, напр. "10.8.0.0/24". Пусто = проверка выключена.
GATEWAY_ID = os.getenv("GATEWAY_ID", socket.gethostname())
PROTOCOL_VERSION = 2
SUPPORTED_PROTOCOL_VERSIONS = frozenset({1, PROTOCOL_VERSION})
MASTERDATA_ACK_TIMEOUT_SEC = 10.0
MAX_WS_FRAME_BYTES = 65536

CLOSE_REPLACED = 4000
CLOSE_HEARTBEAT = 4001
CLOSE_RESTART = 1012

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("gateway-ws")

http: httpx.AsyncClient | None = None
image_uploads: ImageUploadManager | None = None


# ---------- кадры Protobuf ----------
# Пустые под-сообщения (Ping/Pong) задаём через SetInParent(): конструктор с пустым
# сообщением не гарантирует, что вариант oneof окажется выбранным.
def ping_frame() -> "ws_pb.Frame":
    f = ws_pb.Frame()
    f.ping.SetInParent()
    return f


def pong_frame() -> "ws_pb.Frame":
    f = ws_pb.Frame()
    f.pong.SetInParent()
    return f


def error_frame(code: int, message: str = "") -> "ws_pb.Frame":
    f = ws_pb.Frame()
    f.error.SetInParent()
    f.error.code = code
    f.error.message = message
    return f


def hello_ok_frame() -> "ws_pb.Frame":
    f = ws_pb.Frame()
    f.hello_ok.server_time_unix_ms = int(time.time() * 1000)
    f.hello_ok.heartbeat_sec = HEARTBEAT_SEC
    return f


def update_frame(kind: str, version: int | None, notice_id: str) -> "ws_pb.Frame":
    f = ws_pb.Frame()
    f.update_available.kind = kind
    f.update_available.notice_id = notice_id
    if version is not None:
        f.update_available.version = version
    return f


def is_supported_protocol_version(version: int) -> bool:
    return version in SUPPORTED_PROTOCOL_VERSIONS


# ---------- события вверх (Fleet Sync) ----------
def new_event() -> "mq_pb.GatewayEvent":
    return mq_pb.GatewayEvent(gateway_id=GATEWAY_ID, ts_unix_ms=int(time.time() * 1000))


def online_event(point_id: str) -> "mq_pb.GatewayEvent":
    ev = new_event()
    ev.point_online.point_id = point_id
    return ev


def offline_event(point_id: str) -> "mq_pb.GatewayEvent":
    ev = new_event()
    ev.point_offline.point_id = point_id
    return ev


def outbox_ready_event(point_id: str, count: int) -> "mq_pb.GatewayEvent":
    ev = new_event()
    ev.point_outbox_ready.point_id = point_id
    ev.point_outbox_ready.count = count
    return ev


# ---------- соединения ----------
@dataclass(eq=False)
class Conn:
    ws: WebSocket
    point_id: str
    token: str
    protocol_version: int = PROTOCOL_VERSION
    last_seen: float = field(default_factory=time.monotonic)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)  # один send за раз
    connection_id: str = field(default_factory=lambda: uuid4().hex)
    pending_masterdata_acks: dict[
        str, asyncio.Future[ws_pb.MasterdataBatchAck]
    ] = field(default_factory=dict)
    pending_order_acks: dict[str, asyncio.Future[bool]] = field(
        default_factory=dict
    )
    pending_business_responses: dict[
        str, asyncio.Future[ws_pb.BusinessResponse]
    ] = field(default_factory=dict)

    async def send(self, frame: "ws_pb.Frame") -> None:
        payload = frame.SerializeToString()
        if len(payload) > MAX_WS_FRAME_BYTES:
            raise ValueError("Protobuf WebSocket frame exceeds 64 KiB")
        async with self.lock:
            await asyncio.wait_for(self.ws.send_bytes(payload), SEND_TIMEOUT_SEC)

    async def close(self, code: int, reason: str = "") -> None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.ws.close(code=code, reason=reason), SEND_TIMEOUT_SEC)


connections: dict[str, Conn] = {}


async def send_masterdata_batch(
    point_id: UUID,
    updates: list[PointUpdate],
) -> dict[int, tuple[str, str | None]]:
    conn = connections.get(str(point_id))
    if conn is None:
        raise ConnectionError(f"point {point_id} is offline")
    if getattr(conn, "protocol_version", PROTOCOL_VERSION) < 2:
        raise ConnectionError(
            f"point {point_id} uses protocol v1 and cannot acknowledge masterdata"
        )

    batches: list[list[PointUpdate]] = []
    current: list[PointUpdate] = []
    for update in updates:
        candidate = current + [update]
        if len(_masterdata_frame(candidate).SerializeToString()) > MAX_WS_FRAME_BYTES:
            if not current:
                raise PermanentDeliveryError(
                    f"masterdata update {update.update_id} exceeds the 64 KiB frame limit"
                )
            batches.append(current)
            current = [update]
            if len(_masterdata_frame(current).SerializeToString()) > MAX_WS_FRAME_BYTES:
                raise PermanentDeliveryError(
                    f"masterdata update {update.update_id} exceeds the 64 KiB frame limit"
                )
        else:
            current = candidate
    if current:
        batches.append(current)

    all_results: dict[int, tuple[str, str | None]] = {}
    for batch_updates in batches:
        all_results.update(await _send_masterdata_subbatch(conn, batch_updates))
    return all_results


ORDER_EVENT_TYPE_MAP = {
    "order.paid": "order_paid",
    "order_paid": "order_paid",
    "order.cancelled": "order_cancelled",
    "order.canceled": "order_cancelled",
    "order_cancelled": "order_cancelled",
}


def normalize_order_event(
    event_type: str,
    payload: dict,
) -> tuple[str, dict]:
    """Map broker order events to the local-app OrderEvent contract."""
    body = payload if isinstance(payload, dict) else {}
    raw_type = (event_type or str(body.get("event_type") or "")).strip()
    inner = body.get("payload") if isinstance(body.get("payload"), dict) else body
    return ORDER_EVENT_TYPE_MAP.get(raw_type, raw_type), inner


async def send_order_event(
    point_id: str,
    event_id: str,
    event_type: str,
    payload: dict,
) -> bool:
    """Send an order event and wait for the point's acknowledgement.

    The broker message must not be acknowledged before the point applies the
    event. ``False`` means the point rejected it or did not answer in time, so
    the caller can schedule a retry.
    """
    conn = connections.get(point_id)
    if conn is None:
        raise ConnectionError(f"point {point_id} is offline")
    if getattr(conn, "protocol_version", PROTOCOL_VERSION) < 2:
        raise ConnectionError(
            f"point {point_id} uses protocol v1 and cannot acknowledge order events"
        )

    event_type, payload = normalize_order_event(event_type, payload)
    frame = ws_pb.Frame()
    event = frame.order_event
    event.event_id = event_id
    event.event_type = event_type
    event.point_id = point_id
    ParseDict(payload, event.payload)

    future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    conn.pending_order_acks[event_id] = future
    try:
        await conn.send(frame)
        return await asyncio.wait_for(
            future,
            timeout=ORDER_EVENT_ACK_TIMEOUT_SEC,
        )
    except asyncio.TimeoutError:
        log.warning(
            "point=%s order event=%s acknowledgement timed out",
            point_id,
            event_id,
        )
        return False
    finally:
        conn.pending_order_acks.pop(event_id, None)


# ---------- исходящие бизнес-запросы к точке ----------
def _business_error(
    response: "ws_pb.BusinessResponse",
    operation: str,
) -> PointBusinessError:
    return PointBusinessError(
        response.error_code or "business_request_failed",
        response.message or f"point rejected {operation}",
    )


def _business_payload(response: "ws_pb.BusinessResponse") -> dict:
    if not response.HasField("payload"):
        return {}
    payload = MessageToDict(response.payload, preserving_proto_field_name=True)
    return payload if isinstance(payload, dict) else {}


async def send_business_request(
    point_id: str,
    frame: "ws_pb.Frame",
    request_id: str,
) -> "ws_pb.BusinessResponse":
    """Send a business request frame to the point and await its correlated response."""
    conn = connections.get(point_id)
    if conn is None:
        raise PointBusinessError("point_offline", f"point {point_id} is offline")
    if getattr(conn, "protocol_version", PROTOCOL_VERSION) < 2:
        raise PointBusinessError(
            "unsupported_protocol",
            f"point {point_id} uses protocol v1 and cannot handle business frames",
        )
    future: asyncio.Future[ws_pb.BusinessResponse] = (
        asyncio.get_running_loop().create_future()
    )
    conn.pending_business_responses[request_id] = future
    try:
        await conn.send(frame)
        return await asyncio.wait_for(future, timeout=BUSINESS_TIMEOUT_SEC)
    except asyncio.TimeoutError as error:
        raise PointBusinessError(
            "point_timeout",
            f"point {point_id} did not answer request {request_id}",
        ) from error
    finally:
        conn.pending_business_responses.pop(request_id, None)


def _reservation_starts_at(value: datetime | str) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return value
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    else:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


async def request_point_reservation_status(
    point_id: str,
    reservation_id: str,
) -> dict:
    request_id = uuid4().hex
    frame = ws_pb.Frame()
    request = frame.get_reservation_status
    request.request_id = request_id
    request.reservation_id = reservation_id
    response = await send_business_request(point_id, frame, request_id)
    if not response.success:
        raise _business_error(response, "fetch_reservation_status")
    return _business_payload(response)


async def place_point_reservation(
    point_id: str,
    *,
    operation_id: str,
    table_number: str,
    starts_at: datetime | str,
    duration_minutes: int,
    guest_id: str = "",
    guest_name: str | None = None,
    guest_count: int | None = None,
    phone: str | None = None,
    notes: str | None = None,
) -> dict:
    request_id = uuid4().hex
    frame = ws_pb.Frame()
    request = frame.place_reservation
    request.request_id = request_id
    request.guest_id = guest_id
    request.idempotency_key = str(operation_id)
    request.point_id = point_id
    reservation: dict = {
        "operation_id": str(operation_id),
        "table_number": table_number,
        "starts_at": _reservation_starts_at(starts_at),
        "duration_minutes": int(duration_minutes),
    }
    for key, value in (
        ("guest_name", guest_name),
        ("guest_count", guest_count),
        ("phone", phone),
        ("notes", notes),
    ):
        if value is not None and value != "":
            reservation[key] = value
    ParseDict(reservation, request.reservation)
    response = await send_business_request(point_id, frame, request_id)
    if not response.success:
        raise _business_error(response, "place_reservation")
    return _business_payload(response)


async def cancel_point_reservation(
    point_id: str,
    reservation_id: str,
    reason: str = "",
) -> dict:
    request_id = uuid4().hex
    frame = ws_pb.Frame()
    request = frame.cancel_reservation
    request.request_id = request_id
    request.reservation_id = reservation_id
    request.reason = reason or ""
    request.point_id = point_id
    response = await send_business_request(point_id, frame, request_id)
    if not response.success:
        raise _business_error(response, "cancel_reservation")
    return _business_payload(response)


async def get_point_tables_availability(
    point_id: str,
    from_unix_ms: int,
    to_unix_ms: int,
    guest_count: int = 0,
) -> dict:
    request_id = uuid4().hex
    frame = ws_pb.Frame()
    request = frame.get_tables_availability
    request.request_id = request_id
    request.point_id = point_id
    request.from_unix_ms = int(from_unix_ms)
    request.to_unix_ms = int(to_unix_ms)
    request.guest_count = int(guest_count)
    response = await send_business_request(point_id, frame, request_id)
    if not response.success:
        raise _business_error(response, "fetch_tables_availability")
    return _business_payload(response)


async def request_point_menu(point_id: str) -> dict:
    request_id = uuid4().hex
    frame = ws_pb.Frame()
    request = frame.menu_request
    request.request_id = request_id
    request.point_id = point_id
    response = await send_business_request(point_id, frame, request_id)
    if not response.success:
        raise _business_error(response, "fetch_menu")
    return _business_payload(response)


async def place_point_online_order(
    point_id: str,
    order: dict,
    *,
    guest_id: str = "",
    idempotency_key: str = "",
) -> dict:
    request_id = uuid4().hex
    frame = ws_pb.Frame()
    request = frame.place_online_order
    request.request_id = request_id
    request.guest_id = guest_id
    request.idempotency_key = idempotency_key
    request.point_id = point_id
    ParseDict(order, request.order)
    response = await send_business_request(point_id, frame, request_id)
    if not response.success:
        raise _business_error(response, "create_order")
    return _business_payload(response)


async def get_point_order_status(
    point_id: str,
    order_id: str,
    *,
    guest_id: str = "",
) -> dict:
    request_id = uuid4().hex
    frame = ws_pb.Frame()
    request = frame.get_order_status
    request.request_id = request_id
    request.guest_id = guest_id
    request.order_id = order_id
    response = await send_business_request(point_id, frame, request_id)
    if not response.success:
        raise _business_error(response, "fetch_order_status")
    return _business_payload(response)


def _masterdata_frame(updates: list[PointUpdate]) -> ws_pb.Frame:
    frame = ws_pb.Frame()
    batch = frame.masterdata_batch
    batch.batch_id = str(uuid4())
    for update in updates:
        item = batch.updates.add()
        item.update_id = update.update_id
        item.kind = update.kind
        item.priority = update.priority
        item.created_at_unix_ms = int(update.created_at.timestamp() * 1000)
        if update.version is not None:
            item.version = update.version
        ParseDict(update.payload, item.payload)
    return frame


async def _send_masterdata_subbatch(
    conn: Conn,
    updates: list[PointUpdate],
) -> dict[int, tuple[str, str | None]]:
    frame = _masterdata_frame(updates)
    batch_id = frame.masterdata_batch.batch_id
    future: asyncio.Future[ws_pb.MasterdataBatchAck] = (
        asyncio.get_running_loop().create_future()
    )
    conn.pending_masterdata_acks[batch_id] = future
    try:
        await conn.send(frame)
        ack = await asyncio.wait_for(future, timeout=MASTERDATA_ACK_TIMEOUT_SEC)
        if ack.batch_id != batch_id:
            raise ValueError("point acknowledged a different masterdata batch")

        status_names = {
            ws_pb.MASTERDATA_UPDATE_STATUS_APPLIED: "applied",
            ws_pb.MASTERDATA_UPDATE_STATUS_DUPLICATE: "duplicate",
            ws_pb.MASTERDATA_UPDATE_STATUS_REJECTED: "rejected",
            ws_pb.MASTERDATA_UPDATE_STATUS_SKIPPED: "skipped",
        }
        results: dict[int, tuple[str, str | None]] = {}
        for result in ack.results:
            status = status_names.get(result.status)
            if status is None or result.update_id in results:
                raise ValueError("point returned an invalid masterdata result")
            results[result.update_id] = (status, result.error_code or None)
        expected_ids = {update.update_id for update in updates}
        if set(results) != expected_ids:
            raise ValueError("point did not acknowledge every masterdata update")
        return results
    except (WebSocketDisconnect, OSError, RuntimeError) as error:
        raise ConnectionError(f"masterdata WebSocket delivery failed: {error}") from error
    finally:
        conn.pending_masterdata_acks.pop(batch_id, None)


def _acknowledge_masterdata(
    conn: Conn,
    ack: ws_pb.MasterdataBatchAck,
) -> None:
    future = conn.pending_masterdata_acks.get(ack.batch_id)
    if future is None or future.done():
        log.warning(
            "Ignoring unexpected masterdata acknowledgement point=%s batch=%s",
            conn.point_id,
            ack.batch_id,
        )
        return
    future.set_result(ack)


async def _receive_outbox_batch(conn: Conn, batch: ws_pb.OutboxBatch) -> None:
    frame = ws_pb.Frame()
    ack = frame.outbox_batch_ack
    ack.batch_id = batch.batch_id
    if not batch.batch_id:
        ack.error_code = "invalid_batch"
        ack.message = "batch_id is required"
        await conn.send(frame)
        return

    try:
        events = [
            OutboxEventRequest(
                event_id=UUID(event.event_id),
                type=event.type,
                occurred_at=datetime.fromtimestamp(
                    event.occurred_at_unix_ms / 1000,
                    tz=timezone.utc,
                ),
                data=(
                    MessageToDict(event.data, preserving_proto_field_name=True)
                    if event.HasField("data")
                    else {}
                ),
            )
            for event in batch.events
        ]
        request = OutboxRequest(point_id=UUID(conn.point_id), events=events)
    except (ValidationError, ValueError, OverflowError, OSError) as error:
        ack.error_code = "invalid_body"
        ack.message = str(error)
        await conn.send(frame)
        return

    source_ip = None
    if conn.ws.client is not None:
        try:
            source_ip = ip_address(conn.ws.client.host)
        except ValueError:
            pass

    try:
        results = await app.state.fleet_service.receive_outbox(
            request,
            f"Bearer {conn.token}",
            source_ip,
        )
    except ApiError as error:
        ack.retryable = error.status_code >= 500
        ack.error_code = error.error_code
        ack.message = error.message
    except Exception as error:
        log.exception("point=%s protobuf outbox processing failed", conn.point_id)
        ack.retryable = True
        ack.error_code = "internal_error"
        ack.message = str(error)
    else:
        statuses = {
            "accepted": ws_pb.OUTBOX_EVENT_STATUS_ACCEPTED,
            "duplicate": ws_pb.OUTBOX_EVENT_STATUS_DUPLICATE,
            "rejected": ws_pb.OUTBOX_EVENT_STATUS_REJECTED,
        }
        for result in results:
            item = ack.results.add()
            item.event_id = str(result.event_id)
            item.status = statuses[result.status]
            item.error_code = result.error_code or ""

    await conn.send(frame)


def _business_response(
    request_id: str,
    operation: str,
    *,
    payload: dict | None = None,
    error_code: str = "",
    message: str = "",
) -> ws_pb.Frame:
    frame = ws_pb.Frame()
    response = frame.business_response
    response.request_id = request_id
    response.operation = operation
    response.success = not error_code
    response.error_code = error_code
    response.message = message
    if payload is not None:
        ParseDict(payload, response.payload)
    return frame


async def _business_http(
    conn: Conn,
    request_id: str,
    operation: str,
    method: str,
    url: str,
    *,
    body: dict | None = None,
    headers: dict[str, str] | None = None,
) -> None:
    if http is None:
        await conn.send(_business_response(request_id, operation, error_code="gateway_not_ready", message="gateway HTTP client is not ready"))
        return
    try:
        response = await http.request(
            method,
            url,
            json=body,
            headers=headers or {},
            timeout=BUSINESS_TIMEOUT_SEC,
        )
        data = response.json()
        if response.is_success:
            await conn.send(_business_response(request_id, operation, payload=data))
        else:
            error_code = data.get("error_code", "business_request_failed") if isinstance(data, dict) else "business_request_failed"
            message = data.get("message", response.reason_phrase) if isinstance(data, dict) else response.reason_phrase
            await conn.send(_business_response(request_id, operation, error_code=error_code, message=message))
    except (httpx.HTTPError, ValueError) as error:
        await conn.send(_business_response(request_id, operation, error_code="business_service_unavailable", message=str(error)))


async def _receive_business_request(conn: Conn, frame: ws_pb.Frame) -> None:
    kind = frame.WhichOneof("body")
    if kind == "menu_request":
        request = frame.menu_request
        if not request.request_id or request.point_id != conn.point_id:
            await conn.send(_business_response(request.request_id, "get_menu", error_code="invalid_request", message="request_id and matching point_id are required"))
            return
        await _business_http(
            conn, request.request_id, "get_menu", "GET",
            f"{MENU_SERVICE_URL}{MENU_SERVICE_PATH.format(point_id=request.point_id)}",
            headers={"X-Internal-Token": INTERNAL_TOKEN},
        )
        return
    if kind == "place_online_order":
        request = frame.place_online_order
        if (
            not request.request_id
            or not request.guest_id
            or request.point_id != conn.point_id
        ):
            await conn.send(_business_response(request.request_id, "place_online_order", error_code="invalid_request", message="request_id, guest_id and matching point_id are required"))
            return
        order = MessageToDict(request.order, preserving_proto_field_name=True) if request.HasField("order") else {}
        order["point_id"] = request.point_id
        idempotency_key = request.idempotency_key or str(
            order.get("operation_id") or order.get("operationId") or ""
        )
        if not idempotency_key:
            await conn.send(_business_response(request.request_id, "place_online_order", error_code="invalid_request", message="operationId is required in the order DTO"))
            return
        await _business_http(
            conn, request.request_id, "place_online_order", "POST",
            f"{ORDER_SERVICE_URL}/internal/v1/business/orders",
            body=order,
            headers={
                "X-Internal-Token": INTERNAL_TOKEN,
                "X-Guest-Id": request.guest_id,
                "Idempotency-Key": idempotency_key,
            },
        )
        return
    if kind == "get_order_status":
        request = frame.get_order_status
        if not request.request_id or not request.order_id or not request.guest_id:
            await conn.send(_business_response(request.request_id, "get_order_status", error_code="invalid_request", message="request_id, order_id and guest_id are required"))
            return
        await _business_http(
            conn, request.request_id, "get_order_status", "GET",
            f"{ORDER_SERVICE_URL}/internal/v1/business/orders/{request.order_id}",
            headers={
                "X-Internal-Token": INTERNAL_TOKEN,
                "X-Guest-Id": request.guest_id,
                "X-Point-Id": conn.point_id,
            },
        )
        return
    await conn.send(_business_response("", "", error_code="unsupported_business_request", message="unsupported business frame"))


# ---------- ответы точки и её WS-пуши ----------
def _receive_business_response(
    conn: Conn,
    response: ws_pb.BusinessResponse,
) -> None:
    future = conn.pending_business_responses.get(response.request_id)
    if future is None or future.done():
        log.info(
            "point=%s ignoring unexpected business response request_id=%s",
            conn.point_id,
            response.request_id,
        )
        return
    future.set_result(response)


def _unix_ms_iso(value: int) -> str:
    moment = (
        datetime.fromtimestamp(value / 1000, tz=timezone.utc)
        if value > 0
        else datetime.now(timezone.utc)
    )
    return moment.isoformat(timespec="milliseconds").replace("+00:00", "Z")


async def _publish_point_push(
    conn: Conn,
    event_id: str,
    event_type: str,
    at_unix_ms: int,
    data: dict,
) -> None:
    if not event_id:
        log.warning(
            "point=%s dropping %s without event_id", conn.point_id, event_type
        )
        return
    fleet_service = getattr(app.state, "fleet_service", None)
    if fleet_service is None:
        log.warning(
            "point=%s dropping %s: fleet service is not ready",
            conn.point_id,
            event_type,
        )
        return
    occurred_at = (
        datetime.fromtimestamp(at_unix_ms / 1000, tz=timezone.utc)
        if at_unix_ms > 0
        else datetime.now(timezone.utc)
    )
    try:
        await fleet_service.publish_point_event(
            point_id=conn.point_id,
            event_id=event_id,
            event_type=event_type,
            occurred_at=occurred_at,
            data=data,
        )
    except Exception:
        log.exception(
            "point=%s failed to publish %s event=%s",
            conn.point_id,
            event_type,
            event_id,
        )


def _push_point_matches(conn: Conn, point_id: str, kind: str) -> bool:
    if point_id and point_id != conn.point_id:
        log.warning(
            "point=%s ignoring %s for point=%s",
            conn.point_id,
            kind,
            point_id,
        )
        return False
    return True


async def _receive_order_status_changed(
    conn: Conn,
    message: ws_pb.OrderStatusChanged,
) -> None:
    if not _push_point_matches(conn, message.point_id, "order_status_changed"):
        return
    if not message.order_id:
        log.warning(
            "point=%s ignoring order_status_changed without order_id",
            conn.point_id,
        )
        return
    at = _unix_ms_iso(message.at_unix_ms)
    if message.item_id:
        event_type = "order_item.status_changed"
        data = {
            "order_id": message.order_id,
            "item_id": message.item_id,
            "old_status": message.old_status,
            "new_status": message.new_status,
            "at": at,
        }
    else:
        event_type = "order.status_changed"
        data = {
            "order_id": message.order_id,
            "old_status": message.old_status,
            "new_status": message.new_status,
            "at": at,
        }
    await _publish_point_push(
        conn, message.event_id, event_type, message.at_unix_ms, data
    )


async def _receive_reservation_status_changed(
    conn: Conn,
    message: ws_pb.ReservationStatusChanged,
) -> None:
    if not _push_point_matches(
        conn, message.point_id, "reservation_status_changed"
    ):
        return
    if not message.reservation_id or not message.new_status:
        log.warning(
            "point=%s ignoring reservation_status_changed without reservation_id/new_status",
            conn.point_id,
        )
        return
    at = _unix_ms_iso(message.at_unix_ms)
    data = {
        "reservation_id": message.reservation_id,
        "table_number": message.table_number,
        "old_status": message.old_status,
        "new_status": message.new_status,
        "reason": message.reason,
        "at": at,
    }
    await _publish_point_push(
        conn,
        message.event_id,
        "reservation.status_changed",
        message.at_unix_ms,
        data,
    )


async def _receive_table_status_changed(
    conn: Conn,
    message: ws_pb.TableStatusChanged,
) -> None:
    if not _push_point_matches(conn, message.point_id, "table_status_changed"):
        return
    if not message.table_number:
        log.warning(
            "point=%s ignoring table_status_changed without table_number",
            conn.point_id,
        )
        return
    at = _unix_ms_iso(message.at_unix_ms)
    data = {
        "table_number": message.table_number,
        "occupancy": message.occupancy,
        "active_reservation_id": message.active_reservation_id,
        "active_reservation_status": message.active_reservation_status,
        "at": at,
    }
    await _publish_point_push(
        conn,
        message.event_id,
        "table.status_changed",
        message.at_unix_ms,
        data,
    )


async def _receive_menu_snapshot(conn: Conn, frame: ws_pb.Frame) -> None:
    request = frame.menu_snapshot
    if not request.request_id or request.point_id != conn.point_id:
        await conn.send(_business_response(
            request.request_id,
            "menu_snapshot",
            error_code="invalid_request",
            message="request_id and matching point_id are required",
        ))
        return
    payload = (
        MessageToDict(request.payload, preserving_proto_field_name=True)
        if request.HasField("payload")
        else {}
    )
    if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
        await conn.send(_business_response(
            request.request_id,
            "menu_snapshot",
            error_code="invalid_body",
            message="payload.items must be a list",
        ))
        return
    await _business_http(
        conn,
        request.request_id,
        "menu_snapshot",
        "PUT",
        f"{MENU_SERVICE_URL}/internal/v1/points/{quote(conn.point_id, safe='')}/menu",
        body={"version": int(request.version), "payload": payload},
        headers={"X-Internal-Token": INTERNAL_TOKEN},
    )


# ---------- загрузка фото блюда через WebSocket ----------

def _image_result_frame(
    *,
    request_id: str,
    success: bool,
    dish_id: str = "",
    image_key: str = "",
    error_code: str = "",
    message: str = "",
    payload: dict | None = None,
) -> "ws_pb.Frame":
    frame = ws_pb.Frame()
    result = frame.dish_image_upload_result
    result.request_id = request_id
    result.dish_id = dish_id
    result.image_key = image_key
    result.success = success
    result.error_code = error_code
    result.message = message
    if payload:
        result.asset_id = str(payload.get("assetId") or "")
        result.size_bytes = int(payload.get("sizeBytes") or 0)
        result.content_type = str(payload.get("contentType") or "")
        result.sha256 = str(payload.get("sha256") or "")
        result.image_url = str(payload.get("imageUrl") or "")
    return frame


async def _forward_image_upload(point_id: str, session: UploadSession) -> dict:
    """Send the completed temp file to restaurant-menu-service as a raw PUT."""
    if http is None:
        raise UploadError("gateway_not_ready", "gateway HTTP client is not ready")

    url = (
        f"{MENU_SERVICE_URL}/internal/v1/points/{quote(point_id, safe='')}"
        f"/images/{quote(session.image_key, safe='')}"
    )
    headers = {
        "X-Internal-Token": INTERNAL_TOKEN,
        "X-Dish-Id": session.dish_id,
        "Content-Type": session.content_type,
    }
    if session.expected_sha256:
        headers["X-Content-SHA256"] = session.expected_sha256

    try:
        with open(session.path, "rb") as body:
            response = await http.put(
                url,
                content=body,
                headers=headers,
                timeout=IMAGE_UPLOAD_TIMEOUT_SEC,
            )
    except httpx.HTTPError as error:
        raise UploadError("storage_unavailable", f"menu service is unavailable: {error}") from error

    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.is_success:
        code = data.get("error_code") if isinstance(data, dict) else None
        message = data.get("message") if isinstance(data, dict) else None
        raise UploadError(code or "storage_unavailable", message or response.reason_phrase)
    if not isinstance(data, dict):
        raise UploadError("storage_unavailable", "menu service returned an unexpected body")
    return data


async def _receive_image_upload(conn: Conn, frame: "ws_pb.Frame") -> None:
    if image_uploads is None:
        await conn.send(
            _image_result_frame(
                request_id="",
                success=False,
                error_code="gateway_not_ready",
                message="image upload is not initialized",
            )
        )
        return

    kind = frame.WhichOneof("body")
    if kind == "dish_image_upload_start":
        message = frame.dish_image_upload_start
        try:
            await image_uploads.start(
                conn.point_id,
                request_id=message.request_id,
                dish_id=message.dish_id,
                image_key=message.image_key,
                content_type=message.content_type,
                total_size=message.total_size,
                sha256=message.sha256,
                owner=conn.connection_id,
            )
        except UploadError as error:
            await conn.send(
                _image_result_frame(
                    request_id=message.request_id,
                    success=False,
                    dish_id=message.dish_id,
                    image_key=message.image_key,
                    error_code=error.error_code,
                    message=error.message,
                )
            )
        return

    if kind == "dish_image_chunk":
        message = frame.dish_image_chunk
        try:
            await image_uploads.chunk(
                conn.point_id,
                request_id=message.request_id,
                index=message.index,
                data=message.data,
            )
        except UploadError as error:
            await conn.send(
                _image_result_frame(
                    request_id=message.request_id,
                    success=False,
                    error_code=error.error_code,
                    message=error.message,
                )
            )
        return

    if kind == "dish_image_upload_complete":
        message = frame.dish_image_upload_complete
        try:
            payload = await image_uploads.complete(
                conn.point_id, request_id=message.request_id
            )
        except UploadError as error:
            await conn.send(
                _image_result_frame(
                    request_id=message.request_id,
                    success=False,
                    error_code=error.error_code,
                    message=error.message,
                )
            )
            return
        await conn.send(
            _image_result_frame(
                request_id=message.request_id,
                success=True,
                payload=payload,
            )
        )


# ---------- авторизация ----------
async def get_token_hash(point_id: str) -> str | None:
    """Load an active point token hash, retaining env hashes for legacy/dev points."""
    try:
        point_uuid = UUID(point_id)
    except ValueError:
        return TOKENS.get(point_id)

    async with session_factory() as session:
        point = await PointRepository(session).get(point_uuid)
    if point is not None:
        return point.point_token_hash if point.status == "active" else None
    return TOKENS.get(point_id)


async def check_token(point_id: str, token: str) -> bool:
    if DEV_MODE and token == "dev":
        return True
    expected = await get_token_hash(point_id)
    if not expected:
        return False
    actual = hashlib.sha256(token.encode()).hexdigest()
    return hmac.compare_digest(actual, expected)


def ip_allowed(ws: WebSocket) -> bool:
    if not ALLOWED_NETS:
        return True
    if ws.client is None:
        return False
    try:
        ip = ipaddress.ip_address(ws.client.host)
    except ValueError:
        return False
    return any(ip in net for net in ALLOWED_NETS)


def require_internal(x_internal_token: str = Header(default="")) -> None:
    if DEV_MODE and not INTERNAL_TOKEN:
        return
    if not hmac.compare_digest(x_internal_token.encode(), INTERNAL_TOKEN.encode()):
        raise HTTPException(status_code=401, detail="bad internal token")


# ---------- вызовы вверх в Fleet Sync ----------
async def emit(ev: "mq_pb.GatewayEvent") -> None:
    """Событие -> Fleet Sync. Сначала RabbitMQ (Protobuf); если он выключен или недоступен —
    запасной HTTP-хук (JSON-представление того же сообщения). Ошибку не пробрасываем:
    Fleet Sync сверится сам (GET /internal/connections и таймер точки)."""
    if await mq.publish_event(ev):
        return
    payload = MessageToDict(ev, preserving_proto_field_name=True)
    if not FLEET_SYNC_URL or http is None:
        log.log(logging.WARNING if mq.enabled else logging.INFO,
                "[событие не доставлено в Fleet Sync] %s", payload)
        return
    try:
        r = await http.post(FLEET_SYNC_URL + FLEET_EVENTS_PATH, json=payload,
                            headers={"X-Internal-Token": INTERNAL_TOKEN})
        r.raise_for_status()
    except Exception as e:
        log.warning("fleet-sync event %s failed: %s", payload, e)


async def deliver_notice(point_id: str, kind: str, version: int | None, notice_id: str) -> dict:
    """Общий путь доставки сигнала вниз: для RabbitMQ и для POST /internal/notify."""
    conn = connections.get(point_id)
    if conn is None:
        return {"delivered": False, "reason": "offline"}  # Fleet Sync оставит в очереди
    try:
        await conn.send(update_frame(kind, version, notice_id))
    except Exception as e:
        log.warning("point=%s notify failed: %s", point_id, e)
        await conn.close(CLOSE_HEARTBEAT, "send failed")
        return {"delivered": False, "reason": "send_failed"}
    return {"delivered": True}


mq = Mq(deliver=deliver_notice, gateway_id=GATEWAY_ID)


# ---------- heartbeat ----------
async def _check_one(conn: Conn) -> None:
    if time.monotonic() - conn.last_seen > HEARTBEAT_SEC * MISSED_PINGS:
        log.info("point=%s heartbeat timeout, closing", conn.point_id)
        await conn.close(CLOSE_HEARTBEAT, "heartbeat timeout")
        return
    try:
        await conn.send(ping_frame())
    except Exception:
        log.info("point=%s ping failed, closing", conn.point_id)
        await conn.close(CLOSE_HEARTBEAT, "ping failed")


async def heartbeat() -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SEC)
        try:
            await asyncio.gather(*(_check_one(c) for c in list(connections.values())))
        except Exception:
            log.exception("heartbeat iteration failed")


@asynccontextmanager
async def lifespan(_: FastAPI):
    global http, image_uploads
    if not DEV_MODE and not INTERNAL_TOKEN:
        raise RuntimeError("INTERNAL_TOKEN обязателен, если DEV_MODE выключен")
    if not DEV_MODE and not ALLOWED_NETS:
        raise RuntimeError("ALLOWED_NETS обязателен, если DEV_MODE выключен")
    fleet_settings = Settings.from_env()
    fleet_settings.validate()
    http = httpx.AsyncClient(timeout=3.0)
    image_uploads = ImageUploadManager(ImageUploadConfig.from_env(), _forward_image_upload)
    mq_task = asyncio.create_task(mq.run()) if mq.enabled else None
    hb_task = asyncio.create_task(heartbeat())
    fleet_mq = RabbitMQ(fleet_settings)
    fleet_service = FleetSyncService(
        fleet_settings,
        session_factory,
        fleet_mq,
        http,
        update_sender=send_masterdata_batch,
    )
    fleet_mq.set_handlers(
        fleet_service.ingest_masterdata,
        fleet_service.handle_gateway_event,
        send_order_event,
    )
    app.state.fleet_settings = fleet_settings
    app.state.fleet_rabbitmq = fleet_mq
    app.state.fleet_service = fleet_service
    fleet_tasks = [
        asyncio.create_task(fleet_mq.run()),
        asyncio.create_task(fleet_service.run_delivery_worker()),
        asyncio.create_task(fleet_service.run_outbox_reconciler()),
        asyncio.create_task(fleet_service.run_gateway_reconciler()),
        asyncio.create_task(fleet_service.run_retention_cleanup()),
    ]
    try:
        yield
    finally:
        hb_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await hb_task
        # Close points before stopping RabbitMQ so their offline events can be published.
        await asyncio.gather(
            *(c.close(CLOSE_RESTART, "server restart") for c in list(connections.values()))
        )
        for _ in range(30):
            if not connections:
                break
            await asyncio.sleep(0.1)
        for task in fleet_tasks:
            task.cancel()
        if mq_task is not None:
            mq_task.cancel()
        await asyncio.gather(
            *fleet_tasks,
            *([mq_task] if mq_task is not None else []),
            return_exceptions=True,
        )
        await http.aclose()
        await dispose_database()


app = FastAPI(title="gateway-ws", lifespan=lifespan)
app.include_router(fleet_router)


@app.exception_handler(ApiError)
async def handle_api_error(_, error: ApiError) -> JSONResponse:
    return JSONResponse(
        status_code=error.status_code,
        content={"error_code": error.error_code, "message": error.message},
    )


# ---------- WebSocket ----------
async def read_hello(ws: WebSocket) -> "ws_pb.Hello | None":
    try:
        data = await asyncio.wait_for(ws.receive_bytes(), HELLO_TIMEOUT_SEC)
        frame = ws_pb.Frame.FromString(data)
    except (asyncio.TimeoutError, WebSocketDisconnect, KeyError, TypeError, DecodeError):
        return None   # таймаут, обрыв, текстовый кадр или не protobuf
    if frame.WhichOneof("body") != "hello":
        return None
    return frame.hello


async def reject(ws: WebSocket, code: int, message: str = "") -> None:
    with contextlib.suppress(Exception):
        await ws.send_bytes(error_frame(code, message).SerializeToString())
        await ws.close(code=1008)


@app.websocket("/ws/v1")
async def ws_endpoint(ws: WebSocket):
    if not ip_allowed(ws):
        await ws.close(code=1008)  # до accept -> HTTP 403
        return
    await ws.accept()

    hello = await read_hello(ws)
    if hello is None:
        await reject(ws, ws_pb.ERROR_CODE_BAD_MESSAGE, "ожидался бинарный кадр Frame{hello}")
        return
    if not is_supported_protocol_version(hello.protocol_version):
        await reject(ws, ws_pb.ERROR_CODE_UNSUPPORTED_VERSION, f"поддерживается версия {PROTOCOL_VERSION}")
        return
    try:
        token_valid = bool(hello.point_id) and await check_token(hello.point_id, hello.token)
    except SQLAlchemyError:
        log.exception("point=%s token lookup failed", hello.point_id)
        await reject(ws, ws_pb.ERROR_CODE_INTERNAL, "ошибка проверки токена")
        return
    if not token_valid:
        await reject(ws, ws_pb.ERROR_CODE_AUTH_FAILED)
        return
    point_id = hello.point_id

    conn = Conn(
        ws=ws,
        point_id=point_id,
        token=hello.token,
        protocol_version=hello.protocol_version,
    )
    old = connections.get(point_id)
    connections[point_id] = conn            # реестр меняем ДО закрытия старого
    try:
        if old is not None:
            log.info("point=%s replaced old connection", point_id)
            await old.close(CLOSE_REPLACED, "replaced by new connection")

        await conn.send(hello_ok_frame())
        log.info("point=%s online", point_id)
        await emit(online_event(point_id))

        while True:
            try:
                frame = ws_pb.Frame.FromString(await ws.receive_bytes())
            except (KeyError, TypeError, DecodeError):  # текстовый кадр или не protobuf
                await conn.send(error_frame(ws_pb.ERROR_CODE_BAD_MESSAGE, "ожидался бинарный Frame"))
                continue
            conn.last_seen = time.monotonic()
            match frame.WhichOneof("body"):
                case "pong":
                    pass
                case "ping":
                    await conn.send(pong_frame())
                case "outbox_ready":
                    await emit(outbox_ready_event(point_id, frame.outbox_ready.count))
                case "outbox_batch":
                    await _receive_outbox_batch(conn, frame.outbox_batch)
                case "masterdata_batch_ack":
                    _acknowledge_masterdata(conn, frame.masterdata_batch_ack)
                case "menu_request" | "place_online_order" | "get_order_status":
                    await _receive_business_request(conn, frame)
                case "business_response":
                    _receive_business_response(conn, frame.business_response)
                case "order_status_changed":
                    await _receive_order_status_changed(conn, frame.order_status_changed)
                case "reservation_status_changed":
                    await _receive_reservation_status_changed(
                        conn, frame.reservation_status_changed
                    )
                case "table_status_changed":
                    await _receive_table_status_changed(conn, frame.table_status_changed)
                case "menu_snapshot":
                    await _receive_menu_snapshot(conn, frame)
                case "dish_image_upload_start" | "dish_image_chunk" | "dish_image_upload_complete":
                    await _receive_image_upload(conn, frame)
                case "order_event_ack":
                    ack = frame.order_event_ack
                    pending = conn.pending_order_acks.get(ack.event_id)
                    if pending is None or pending.done():
                        log.info(
                            "point=%s unexpected order event ack=%s accepted=%s",
                            point_id,
                            ack.event_id,
                            ack.accepted,
                        )
                    else:
                        if not ack.accepted:
                            log.warning(
                                "point=%s rejected order event=%s code=%s",
                                point_id,
                                ack.event_id,
                                ack.error_code,
                            )
                        pending.set_result(bool(ack.accepted))
                case None:
                    # Пустой кадр (b"") — невалидное сообщение; сохраняем BAD_MESSAGE.
                    await conn.send(error_frame(ws_pb.ERROR_CODE_BAD_MESSAGE, "пустой кадр"))
                case _:
                    # Неизвестный/неожиданный oneof (в т.ч. пуши 26/27/28 и
                    # BusinessResponse): не рвём соединение и не шлём Error.
                    log.warning(
                        "point=%s ignoring unsupported frame=%s",
                        point_id,
                        frame.WhichOneof("body"),
                    )
    except WebSocketDisconnect:
        pass
    except Exception:
        log.exception("point=%s handler failed", point_id)
    finally:
        # offline шлём только если это соединение всё ещё актуальное;
        # иначе точка уже переподключилась, и offline затёр бы её online
        if connections.get(point_id) is conn:
            del connections[point_id]
            log.info("point=%s offline", point_id)
            await emit(offline_event(point_id))
        for pending in conn.pending_masterdata_acks.values():
            if not pending.done():
                pending.set_exception(ConnectionError("point WebSocket disconnected"))
        for pending in conn.pending_order_acks.values():
            if not pending.done():
                pending.set_result(False)
        for pending in conn.pending_business_responses.values():
            if not pending.done():
                pending.set_exception(
                    PointBusinessError("point_offline", "point WebSocket disconnected")
                )
        if image_uploads is not None:
            removed = image_uploads.discard_all(point_id, owner=conn.connection_id)
            if removed:
                log.info("point=%s discarded %d unfinished image upload(s)", point_id, removed)


# ---------- внутренний API (для Fleet Sync; JSON — запасной путь, основной — RabbitMQ) ----------
class Notify(BaseModel):
    point_id: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    version: int | None = None
    notice_id: str = Field(min_length=1)


@app.post("/internal/notify", dependencies=[Depends(require_internal)])
async def notify(body: Notify) -> dict:
    return await deliver_notice(body.point_id, body.kind, body.version, body.notice_id)


@app.get("/internal/connections", dependencies=[Depends(require_internal)])
async def list_connections() -> dict:
    # Fleet Sync вызывает после своего рестарта и по gateway.started, чтобы сверить, кто online
    return {"points": sorted(connections)}


# ---------- внутренний HTTP API для облачных сервисов (booking/order/menu) ----------
class InternalPlaceReservation(BaseModel):
    operation_id: str = Field(min_length=1)
    table_number: str = Field(min_length=1)
    starts_at: datetime
    duration_minutes: int = Field(default=60, ge=1)
    guest_id: str = ""
    guest_name: str | None = None
    guest_count: int | None = None
    phone: str | None = None
    notes: str | None = None


class InternalCancelReservation(BaseModel):
    reason: str = ""


def _point_error_status(error_code: str) -> int:
    return {
        "point_offline": 503,
        "unsupported_protocol": 503,
        "point_timeout": 504,
        "not_found": 404,
        "bad_request": 400,
        "conflict": 409,
        "point_id_mismatch": 409,
    }.get(error_code, 502)


async def _call_point(awaitable):
    try:
        return await awaitable
    except PointBusinessError as error:
        raise ApiError(
            _point_error_status(error.error_code),
            error.error_code,
            error.message,
        ) from error


@app.get(
    "/internal/v1/points/{point_id}/reservations/{reservation_id}",
    dependencies=[Depends(require_internal)],
)
async def internal_get_reservation_status(
    point_id: str,
    reservation_id: str,
) -> dict:
    return await _call_point(
        request_point_reservation_status(point_id, reservation_id)
    )


@app.post(
    "/internal/v1/points/{point_id}/reservations",
    dependencies=[Depends(require_internal)],
)
async def internal_place_reservation(
    point_id: str,
    body: InternalPlaceReservation,
) -> dict:
    return await _call_point(
        place_point_reservation(
            point_id,
            operation_id=body.operation_id,
            table_number=body.table_number,
            starts_at=body.starts_at,
            duration_minutes=body.duration_minutes,
            guest_id=body.guest_id,
            guest_name=body.guest_name,
            guest_count=body.guest_count,
            phone=body.phone,
            notes=body.notes,
        )
    )


@app.post(
    "/internal/v1/points/{point_id}/reservations/{reservation_id}/cancel",
    dependencies=[Depends(require_internal)],
)
async def internal_cancel_reservation(
    point_id: str,
    reservation_id: str,
    body: InternalCancelReservation | None = None,
) -> dict:
    return await _call_point(
        cancel_point_reservation(
            point_id,
            reservation_id,
            reason=(body.reason if body else ""),
        )
    )


@app.get(
    "/internal/v1/points/{point_id}/tables/availability",
    dependencies=[Depends(require_internal)],
)
async def internal_tables_availability(
    point_id: str,
    from_unix_ms: int,
    to_unix_ms: int,
    guest_count: int = 0,
) -> dict:
    return await _call_point(
        get_point_tables_availability(
            point_id, from_unix_ms, to_unix_ms, guest_count
        )
    )


@app.get(
    "/internal/v1/points/{point_id}/menu",
    dependencies=[Depends(require_internal)],
)
async def internal_point_menu(point_id: str) -> dict:
    return await _call_point(request_point_menu(point_id))


@app.post(
    "/internal/v1/points/{point_id}/orders",
    dependencies=[Depends(require_internal)],
)
async def internal_place_order(
    point_id: str,
    body: dict,
) -> dict:
    return await _call_point(
        place_point_online_order(
            point_id,
            body,
            guest_id=str(body.get("guest_id") or ""),
            idempotency_key=str(
                body.get("idempotency_key")
                or body.get("operation_id")
                or body.get("operationId")
                or ""
            ),
        )
    )


@app.get(
    "/internal/v1/points/{point_id}/orders/{order_id}",
    dependencies=[Depends(require_internal)],
)
async def internal_order_status(
    point_id: str,
    order_id: str,
    guest_id: str = "",
) -> dict:
    return await _call_point(
        get_point_order_status(point_id, order_id, guest_id=guest_id)
    )


@app.get("/healthz")
async def healthz() -> JSONResponse:
    database_status = "connected"
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
    except SQLAlchemyError:
        log.exception("database health check failed")
        database_status = "unavailable"
    fleet_mq_status = app.state.fleet_rabbitmq.status
    ok = (
        database_status == "connected"
        and fleet_mq_status == "connected"
        and (not mq.enabled or mq.status == "connected")
    )
    return JSONResponse(
        status_code=200 if ok else 503,
        content={
            "ok": ok,
            "connections": len(connections),
            "mq": mq.status,
            "fleet_sync_mq": fleet_mq_status,
            "database": database_status,
        },
    )
