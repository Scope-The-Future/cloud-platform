from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.schemas import CreateOrderRequest
from app.db.models import (
    OnlineOrder,
    OnlineOrderItem,
    OnlineOrderItemModifier,
    OrderOutbox,
)
from app.infrastructure import gateway
from app.infrastructure.repositories import OrderRepository

from .errors import ApiError


PAY_DEADLINE_SECONDS = int(os.getenv("PAY_DEADLINE_SECONDS", "900"))
CONFIRM_DEADLINE_SECONDS = int(
    os.getenv("CONFIRM_DEADLINE_SECONDS", "900")
)
DEV_MODE = os.getenv("DEV_MODE", "0") == "1"
MAX_ORDER_TOTAL = Decimal("99999999.99")
MENU_SERVICE_URL = os.getenv(
    "RESTAURANT_MENU_SERVICE_URL",
    "http://localhost:8002",
).rstrip("/")
PAYMENT_SERVICE_URL = os.getenv("PAYMENT_SERVICE_URL", "").rstrip("/")
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "")

# The point application still uses its local status names. Cloud keeps a
# smaller canonical set, so point events are translated before the rank check.
POINT_STATUS_ALIASES: dict[str, str] = {
    "accepted": "sent_to_kitchen",
    "new_order": "sent_to_kitchen",
    "inprogress": "cooking",
    "in_progress": "cooking",
    "canceled": "cancelled",
}
POINT_PAYMENT_STATUSES = frozenset({"paid"})
# Point events that carry a snapshot of an order, not a status transition:
# ``order.created`` describes the freshly placed order (``accepted``) and must
# not move a cloud order past ``new`` before it is paid.
POINT_NON_STATUS_EVENTS = frozenset({"order.created"})


def _order_operation_id(order_id: UUID, idempotency_key: Any) -> str:
    """Stable point-side operation id for a cloud order.

    The website uses a UUID Idempotency-Key, which is reused as operation_id so
    the point deduplicates place_online_order retries. Non-UUID keys fall back
    to the cloud order id (also a UUID) so events can still be correlated.
    """
    if idempotency_key:
        try:
            return str(UUID(str(idempotency_key)))
        except (TypeError, ValueError, AttributeError):
            pass
    return str(order_id)


def _normalize_order_ref(value: Any) -> str | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return str(UUID(text))
    except (TypeError, ValueError, AttributeError):
        return text.lower()


def normalize_point_status(value: Any) -> str:
    """Translate local/app enum names (for example ``Accepted``) to cloud ones."""
    key = str(value or "").strip().lower().replace(" ", "_").replace("-", "_")
    return POINT_STATUS_ALIASES.get(key, key)


def _first_present(raw: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def normalize_menu_item(raw: dict[str, Any]) -> dict[str, Any]:
    """Accept both cloud snake_case and local-app camelCase menu items."""
    item = dict(raw)
    dish_id = _first_present(raw, "dish_id", "dishId", "id")
    if dish_id is not None:
        item["dish_id"] = str(dish_id)
        item.setdefault("id", str(dish_id))

    availability = raw.get("availability")
    if not isinstance(availability, dict):
        availability = {}

    for canonical, aliases in (
        ("can_deliver", ("can_deliver", "canDeliver")),
        ("stop_list", ("stop_list", "stopList")),
        ("is_available", ("is_available", "isAvailable")),
    ):
        value = _first_present(raw, *aliases)
        if value is None:
            value = _first_present(availability, *aliases)
        if value is not None and canonical not in item:
            item[canonical] = value

    base_price = _first_present(raw, "base_price", "basePrice", "price")
    if base_price is not None and "base_price" not in item:
        item["base_price"] = base_price
    local_price = _first_present(raw, "local_price", "localPrice")
    if local_price is None:
        local_price = _first_present(
            availability, "local_price", "localPrice"
        )
    if local_price is None and "price" in raw:
        local_price = raw["price"]
    if local_price is not None and "local_price" not in item:
        item["local_price"] = local_price

    modifiers = _first_present(raw, "modifier_options", "modifierOptions")
    if isinstance(modifiers, list):
        normalized_modifiers: list[dict[str, Any]] = []
        for modifier in modifiers:
            if not isinstance(modifier, dict):
                continue
            option = dict(modifier)
            option_id = _first_present(
                modifier, "id", "option_id", "optionId"
            )
            if option_id is not None:
                option["id"] = str(option_id)
                option.setdefault("option_id", str(option_id))
            price_delta = _first_present(
                modifier, "price_delta", "priceDelta"
            )
            if price_delta is not None:
                option["price_delta"] = price_delta
            normalized_modifiers.append(option)
        item["modifier_options"] = normalized_modifiers
    return item

DEV_MENU: dict[str, dict[str, Any]] = {
    "dish-1": {
        "dish_id": "dish-1",
        "can_deliver": True,
        "is_available": True,
        "stop_list": False,
        "base_price": 100,
        "modifier_options": [
            {"id": "option-1", "price_delta": 20},
        ],
    },
    "dish-stop": {
        "dish_id": "dish-stop",
        "can_deliver": True,
        "is_available": True,
        "stop_list": True,
        "base_price": 100,
    },
}


def now() -> datetime:
    return datetime.now(timezone.utc)


def money(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01")))


def decimal(value: Any) -> Decimal:
    return Decimal(str(value))


def iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def serialize_order(order: OnlineOrder) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for item in order.items:
        items.append(
            {
                "dish_id": item.dish_id,
                "quantity": item.quantity,
                "unit_price": money(item.unit_price),
                "course": item.course,
                "seat": item.seat,
                "notes": item.notes,
                "modifiers": [
                    {
                        "option_id": str(modifier.option_id),
                        "price_delta": money(modifier.price_delta),
                    }
                    for modifier in item.modifiers
                ],
                "line_total": money(item.line_total),
            }
        )
    return {
        "id": str(order.id),
        "guest_id": order.guest_id,
        "point_id": order.point_id,
        "status": order.status,
        "payment_status": order.payment_status,
        "table_number": order.table_number,
        "covers": order.covers,
        "currency": order.currency,
        "total": money(order.total),
        "pay_deadline": iso(order.pay_deadline),
        "confirm_deadline": iso(order.confirm_deadline),
        "cancel_reason": order.cancel_reason,
        "created_at": iso(order.created_at),
        "updated_at": iso(order.updated_at),
        "items": items,
    }


class OrderService:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._repository = OrderRepository(session)

    async def create_order(
        self,
        guest_id: str,
        idempotency_key: str,
        payload: CreateOrderRequest,
        request_hash: str,
    ) -> tuple[dict[str, Any], int]:
        async with self._session.begin():
            existing = await self._repository.get_by_idempotency(
                guest_id,
                idempotency_key,
            )
        if existing:
            if existing.request_hash != request_hash:
                raise ApiError(
                    409,
                    "idempotency_conflict",
                    "Idempotency-Key is already used with another body",
                )
            return serialize_order(existing), 200

        menu = await self._fetch_menu(payload.point_id)
        if menu.get("not_found"):
            raise ApiError(
                404,
                "point_not_found",
                "Point does not exist or does not accept online orders",
            )
        if not menu.get("accepts_online_orders", True):
            raise ApiError(
                404,
                "point_not_found",
                "Point does not accept online orders",
            )

        unavailable: list[dict[str, str]] = []
        order_items: list[OnlineOrderItem] = []
        total = Decimal("0")
        for requested in payload.items:
            menu_item = menu["items"].get(requested.dish_id)
            if not menu_item:
                unavailable.append(
                    {"dish_id": requested.dish_id, "reason": "not_in_menu"}
                )
                continue
            if menu_item.get("can_deliver") is False:
                unavailable.append(
                    {"dish_id": requested.dish_id, "reason": "not_deliverable"}
                )
                continue
            if menu_item.get("stop_list") is True:
                unavailable.append(
                    {"dish_id": requested.dish_id, "reason": "stop_list"}
                )
                continue
            if menu_item.get("is_available") is False:
                unavailable.append(
                    {"dish_id": requested.dish_id, "reason": "not_available"}
                )
                continue

            base_price = decimal(
                menu_item.get("local_price")
                if menu_item.get("local_price") is not None
                else menu_item.get("base_price", 0)
            )
            options = {
                str(option.get("id") or option.get("option_id")): option
                for option in (
                    menu_item.get("modifier_options")
                    or menu_item.get("options")
                    or []
                )
            }
            modifiers: list[OnlineOrderItemModifier] = []
            modifier_invalid = False
            for option_id in requested.modifier_option_ids:
                option = options.get(option_id)
                if not option:
                    modifier_invalid = True
                    break
                modifiers.append(
                    OnlineOrderItemModifier(
                        item_id=uuid4(),
                        option_id=option_id,
                        price_delta=decimal(option.get("price_delta", 0)),
                    )
                )
            if modifier_invalid:
                unavailable.append(
                    {"dish_id": requested.dish_id, "reason": "modifier_invalid"}
                )
                continue

            modifier_delta = sum(
                (modifier.price_delta for modifier in modifiers),
                Decimal("0"),
            )
            line_total = (base_price + modifier_delta) * requested.quantity
            item_id = uuid4()
            for modifier in modifiers:
                modifier.item_id = item_id
            order_items.append(
                OnlineOrderItem(
                    id=item_id,
                    dish_id=requested.dish_id,
                    quantity=requested.quantity,
                    unit_price=base_price,
                    line_total=line_total,
                    course=requested.course,
                    seat=requested.seat,
                    notes=requested.notes,
                    modifiers=modifiers,
                )
            )
            total += line_total

        if unavailable:
            raise ApiError(
                409,
                "item_unavailable",
                "One or more order items are unavailable",
                unavailable_items=unavailable,
            )

        if total > MAX_ORDER_TOTAL:
            raise ApiError(
                400,
                "invalid_body",
                "Order total is too large",
            )

        created_at = now()
        order_id = uuid4()
        operation_id = _order_operation_id(order_id, idempotency_key)
        order = OnlineOrder(
            id=order_id,
            guest_id=guest_id,
            point_id=payload.point_id,
            status="new",
            payment_status="pending",
            table_number=payload.table_number,
            covers=payload.covers,
            total=total,
            currency="RUB",
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            local_order_id=None,
            pay_deadline=created_at + timedelta(seconds=PAY_DEADLINE_SECONDS),
            confirm_deadline=None,
            cancel_reason=None,
            created_at=created_at,
            updated_at=created_at,
            items=order_items,
        )
        if gateway.enabled():
            await self._place_order_on_point(order, guest_id, operation_id)
        await self._repository.add(order)
        await self._repository.add_history(order, "guest")
        try:
            await self._session.flush()
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            existing = await self._repository.get_by_idempotency(
                guest_id,
                idempotency_key,
            )
            if existing and existing.request_hash == request_hash:
                return serialize_order(existing), 200
            raise ApiError(
                409,
                "idempotency_conflict",
                "Idempotency-Key is already used with another body",
            ) from exc
        return serialize_order(order), 201

    async def get_order(
        self,
        order_id: UUID,
        guest_id: str,
        point_id: str | None = None,
    ) -> dict[str, Any]:
        order = await self._repository.get(order_id)
        self._require_guest(order, guest_id)
        if point_id is not None and order.point_id != point_id:
            raise ApiError(
                403,
                "forbidden",
                "Order belongs to another point",
            )
        return serialize_order(order)

    async def list_orders(
        self,
        guest_id: str,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        orders = await self._repository.list_for_guest(
            guest_id,
            limit,
            offset,
        )
        has_next = len(orders) > limit
        page = list(orders[:limit])
        return {
            "orders": [serialize_order(order) for order in page],
            "next_cursor": str(offset + limit) if has_next else None,
        }

    async def start_payment(
        self,
        order_id: UUID,
        guest_id: str,
    ) -> dict[str, Any]:
        async with self._session.begin():
            order = await self._repository.get(order_id)
            self._require_guest(order, guest_id)
            self._validate_payable(order)
            if order.transaction_id:
                return {
                    "transaction_id": order.transaction_id,
                    "confirmation": {"mode": "existing", "status": "pending"},
                }
            amount = order.total
            currency = order.currency

        payload = await self._create_payment(order_id, amount, currency)

        async with self._session.begin():
            locked = await self._repository.get_for_update(order_id)
            self._require_guest(locked, guest_id)
            self._validate_payable(locked)
            if locked.transaction_id:
                return {
                    "transaction_id": locked.transaction_id,
                    "confirmation": {"mode": "existing", "status": "pending"},
                }
            locked.transaction_id = str(payload["transaction_id"])
            locked.updated_at = now()

        return {
            "transaction_id": payload["transaction_id"],
            "confirmation": payload.get("confirmation", {}),
        }

    def _validate_payable(self, order: OnlineOrder) -> None:
        if (
            order.status != "new"
            or order.payment_status not in {"pending", "failed"}
            or now() > order.pay_deadline
        ):
            raise ApiError(
                409,
                "invalid_state",
                "Order cannot be paid in its current state",
            )

    async def _create_payment(
        self,
        order_id: UUID,
        amount: Decimal,
        currency: str,
    ) -> dict[str, Any]:
        if not PAYMENT_SERVICE_URL:
            return {
                "transaction_id": str(uuid4()),
                "confirmation": {"mode": "stub", "status": "pending"},
            }
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{PAYMENT_SERVICE_URL}/api/v1/transactions",
                    json={
                        "order_id": str(order_id),
                        "amount": money(amount),
                        "currency": currency,
                    },
                    timeout=5,
                )
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ApiError(
                503,
                "payment_unavailable",
                "Payment service is unavailable",
            ) from exc
        if not payload.get("transaction_id"):
            raise ApiError(
                502,
                "payment_invalid_response",
                "Payment service returned no transaction",
            )
        return payload

    async def cancel_order(
        self,
        order_id: UUID,
        guest_id: str,
    ) -> dict[str, Any]:
        refund: tuple[UUID, Decimal, str] | None = None
        async with self._session.begin():
            order = await self._repository.get_for_update(order_id)
            self._require_guest(order, guest_id)
            if order.status != "new":
                raise ApiError(
                    409,
                    "invalid_state",
                    "Order can be cancelled only before it reaches the point",
                )
            order.status = (
                "closed_cancelled"
                if order.payment_status != "paid"
                else "cancelled"
            )
            order.cancel_reason = "guest"
            if order.payment_status == "paid":
                order.payment_status = "refund_pending"
                refund = (order.id, order.total, order.currency)
            order.updated_at = now()
            await self._repository.add_history(order, "guest")
            await self._add_cancelled_outbox(order)
            await self._session.flush()
        if refund:
            await self._request_refund(*refund)
        return serialize_order(order)

    async def _request_refund(
        self,
        order_id: UUID,
        amount: Decimal,
        currency: str,
    ) -> None:
        if not PAYMENT_SERVICE_URL:
            return
        try:
            async with httpx.AsyncClient() as client:
                response = await client.post(
                    f"{PAYMENT_SERVICE_URL}/api/v1/refunds",
                    json={
                        "order_id": str(order_id),
                        "amount": money(amount),
                        "currency": currency,
                    },
                    headers={"Idempotency-Key": f"refund:{order_id}"},
                    timeout=5,
                )
                response.raise_for_status()
        except httpx.HTTPError:
            return

    async def handle_payment_event(
        self,
        message_id: str,
        event_type: str,
        order_id: UUID,
        *,
        amount: float | None = None,
        transaction_id: str | None = None,
    ) -> None:
        refund: tuple[UUID, Decimal, str] | None = None
        async with self._session.begin():
            if await self._repository.history_event_exists(message_id):
                return
            order = await self._repository.get_for_update(order_id)
            if order is None:
                return
            if await self._repository.history_event_exists(message_id):
                return
            if transaction_id and order.transaction_id and transaction_id != order.transaction_id:
                raise ApiError(
                    409,
                    "payment_mismatch",
                    "Payment event transaction does not match the order",
                )
            if amount is not None and abs(decimal(amount) - order.total) > Decimal("0.01"):
                raise ApiError(
                    409,
                    "payment_mismatch",
                    "Payment event amount does not match the order",
                )
            if event_type == "payment.succeeded":
                if order.status == "new" and order.payment_status in {
                    "pending",
                    "failed",
                }:
                    order.payment_status = "paid"
                    # The paid order is handed over to the point for cooking, so
                    # the customer site must leave the "new" state immediately.
                    order.status = "sent_to_kitchen"
                    order.confirm_deadline = now() + timedelta(
                        seconds=CONFIRM_DEADLINE_SECONDS
                    )
                    await self._add_paid_outbox(order)
                elif order.status in {"cancelled", "closed_cancelled"}:
                    order.payment_status = "refund_pending"
                    refund = (order.id, order.total, order.currency)
            elif event_type == "payment.failed" and order.status == "new":
                order.payment_status = "failed"
            elif event_type == "refund.succeeded":
                if order.payment_status in {"paid", "refund_pending"}:
                    order.payment_status = "refunded"
                    order.status = "closed_cancelled"
            elif event_type == "refund.failed":
                order.payment_status = "refund_pending"
            order.updated_at = now()
            await self._repository.add_history(order, "payment", message_id)
        if refund:
            await self._request_refund(*refund)

    async def handle_point_event(
        self,
        payload: dict[str, Any],
    ) -> None:
        event_id = str(payload["event_id"])
        point_id = str(payload["point_id"])
        order_ref = str(payload.get("order_id") or "")
        if str(payload.get("event_type") or "") in POINT_NON_STATUS_EVENTS:
            # The point reports the creation of the order it was asked to place
            # (``accepted``) before the guest has paid; that snapshot must not
            # move the cloud order out of ``new``.
            return
        refund: tuple[UUID, Decimal, str] | None = None
        async with self._session.begin():
            if await self._repository.history_event_exists(event_id):
                return
            order = None
            try:
                order = await self._repository.get_for_update(UUID(order_ref))
            except (TypeError, ValueError, AttributeError):
                order = None
            if order is None or order.point_id != point_id:
                # Point status events carry the point-side order id returned
                # by place_online_order, not the cloud order id.
                local_ref = _normalize_order_ref(order_ref)
                if local_ref:
                    order = await self._repository.get_by_local_order_id(
                        point_id,
                        local_ref,
                    )
            if order is None or order.point_id != point_id:
                return
            if await self._repository.history_event_exists(event_id):
                return
            rank = {
                "new": 0,
                "sent_to_kitchen": 1,
                "cooking": 2,
                "ready": 3,
                "served": 4,
                "closed": 5,
                "cancelled": 6,
                "closed_cancelled": 7,
            }
            reported_status = normalize_point_status(payload["status"])
            if reported_status in POINT_PAYMENT_STATUSES:
                changed = False
                if order.payment_status != "paid":
                    order.payment_status = "paid"
                    changed = True
                if order.status == "new":
                    # The point confirmed the paid order (e.g. it was created
                    # there from order.paid), so move it to the kitchen queue.
                    order.status = "sent_to_kitchen"
                    changed = True
                if changed:
                    order.updated_at = now()
                    await self._repository.add_history(order, "point", event_id)
                return
            next_status = reported_status
            if next_status not in rank:
                return
            if rank[next_status] <= rank.get(order.status, -1):
                return
            if order.status == "new" and next_status not in {
                "sent_to_kitchen",
                "cancelled",
            }:
                return
            order.status = next_status
            if next_status == "cancelled":
                reason = str(
                    payload.get("reason")
                    or payload.get("cancelReason")
                    or payload.get("cancel_reason")
                    or ""
                )
                order.cancel_reason = (
                    reason
                    if reason in {"stop_list", "out_of_ingredients"}
                    else "guest"
                )
                if order.payment_status == "paid":
                    order.payment_status = "refund_pending"
                    refund = (order.id, order.total, order.currency)
            order.updated_at = now()
            await self._repository.add_history(order, "point", event_id)
        if refund:
            await self._request_refund(*refund)

    async def run_timers(self) -> int:
        current = now()
        processed = 0
        refunds: list[tuple[UUID, Decimal, str]] = []
        async with self._session.begin():
            orders = await self._repository.list_due(current)
            for order in orders:
                if (
                    order.payment_status in {"pending", "failed"}
                    and current > order.pay_deadline
                ):
                    order.status = "closed_cancelled"
                    order.cancel_reason = "payment_timeout"
                elif (
                    order.payment_status == "paid"
                    and order.confirm_deadline
                    and current > order.confirm_deadline
                ):
                    order.status = "cancelled"
                    order.payment_status = "refund_pending"
                    order.cancel_reason = "point_timeout"
                    refunds.append((order.id, order.total, order.currency))
                else:
                    continue
                order.updated_at = current
                await self._repository.add_history(order, "timer")
                processed += 1
        for refund in refunds:
            await self._request_refund(*refund)
        return processed

    async def list_outbox(self) -> list[dict[str, Any]]:
        messages = await self._repository.list_outbox()
        return [
            {
                "id": str(message.id),
                "order_id": str(message.order_id),
                "exchange": message.exchange,
                "routing_key": message.routing_key,
                "message_id": message.message_id,
                "body": message.body,
                "created_at": iso(message.created_at),
                "published_at": iso(message.published_at),
            }
            for message in messages
        ]

    async def _place_order_on_point(
        self,
        order: OnlineOrder,
        guest_id: str,
        operation_id: str,
    ) -> None:
        """Create the order on the local point before payment via gateway-ws."""
        body = {
            "guest_id": guest_id,
            "operation_id": operation_id,
            "idempotency_key": operation_id,
            "table_number": order.table_number,
            "covers": order.covers,
            "items": [
                {
                    "menu_item_id": item.dish_id,
                    "qty": item.quantity,
                    "course": item.course,
                    "seat": item.seat,
                    "notes": item.notes,
                }
                for item in order.items
            ],
        }
        try:
            placed = await gateway.place_online_order(order.point_id, body)
        except gateway.GatewayError as error:
            raise ApiError(
                error.status_code,
                error.error_code,
                error.message,
            ) from error
        order.local_order_id = _normalize_order_ref(
            gateway.point_order_id(placed)
        )

    async def _fetch_menu(self, point_id: str) -> dict[str, Any]:
        try:
            async with httpx.AsyncClient() as client:
                response = await client.get(
                    f"{MENU_SERVICE_URL}/api/v1/points/{point_id}/menu",
                    headers=(
                        {"X-Internal-Token": INTERNAL_TOKEN}
                        if INTERNAL_TOKEN
                        else {}
                    ),
                    timeout=5,
                )
                if response.status_code == 404:
                    if DEV_MODE:
                        return {
                            "accepts_online_orders": True,
                            "items": DEV_MENU,
                        }
                    return {"not_found": True}
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            if DEV_MODE:
                return {
                    "accepts_online_orders": True,
                    "items": DEV_MENU,
                }
            raise ApiError(
                503,
                "menu_unavailable",
                "restaurant-menu-service is unavailable",
            ) from exc

        if isinstance(payload, list):
            items_payload = payload
        elif isinstance(payload, dict):
            items_payload = (
                payload.get("items")
                or payload.get("dishes")
                or []
            )
        else:
            items_payload = []
        if isinstance(items_payload, dict):
            raw_items = list(items_payload.values())
        else:
            raw_items = items_payload
        items: dict[str, dict[str, Any]] = {}
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            normalized = normalize_menu_item(raw_item)
            key = str(
                normalized.get("dish_id") or normalized.get("id") or ""
            )
            if key:
                items[key] = normalized
        accepts_online_orders = True
        if isinstance(payload, dict):
            value = _first_present(
                payload,
                "accepts_online_orders",
                "acceptsOnlineOrders",
            )
            if value is not None:
                accepts_online_orders = bool(value)
        return {
            "accepts_online_orders": accepts_online_orders,
            "items": items,
        }

    async def _add_paid_outbox(self, order: OnlineOrder) -> None:
        operation_id = _order_operation_id(
            order.id,
            getattr(order, "idempotency_key", None),
        )
        body = {
            "kind": "online_order",
            "version": 2,
            "point_id": order.point_id,
            "event_type": "order.paid",
            "payload": {
                "order_id": str(order.id),
                "operation_id": operation_id,
                "created_at": iso(order.created_at),
                "total": money(order.total),
                "payment_status": order.payment_status,
                "table_number": order.table_number,
                "covers": order.covers,
                "items": [
                    {
                        "dish_id": item.dish_id,
                        "quantity": item.quantity,
                        "unit_price": money(item.unit_price),
                        "course": item.course,
                        "seat": item.seat,
                        "notes": item.notes,
                        "modifiers": [
                            {
                                "option_id": str(modifier.option_id),
                                "price_delta": money(modifier.price_delta),
                            }
                            for modifier in item.modifiers
                        ],
                    }
                    for item in order.items
                ],
            },
        }
        await self._repository.add_outbox(
            OrderOutbox(
                order_id=order.id,
                exchange="platform.orders",
                routing_key="point.order.paid",
                message_id=str(order.id),
                body=body,
            )
        )

    async def _add_cancelled_outbox(self, order: OnlineOrder) -> None:
        operation_id = _order_operation_id(
            order.id,
            getattr(order, "idempotency_key", None),
        )
        body = {
            "kind": "online_order",
            "version": 2,
            "point_id": order.point_id,
            "event_type": "order.cancelled",
            "payload": {
                "order_id": str(order.id),
                "operation_id": operation_id,
                "reason": order.cancel_reason or "guest",
            },
        }
        await self._repository.add_outbox(
            OrderOutbox(
                order_id=order.id,
                exchange="platform.orders",
                routing_key="point.order.cancelled",
                message_id=f"{order.id}:cancelled",
                body=body,
            )
        )

    def _require_guest(
        self,
        order: OnlineOrder | None,
        guest_id: str,
    ) -> OnlineOrder:
        if order is None:
            raise ApiError(
                404,
                "order_not_found",
                "Order not found",
            )
        if order.guest_id != guest_id:
            raise ApiError(
                403,
                "forbidden",
                "Order belongs to another guest",
            )
        return order

    @staticmethod
    def _is_uuid(value: str) -> bool:
        try:
            UUID(value)
            return True
        except ValueError:
            return False


def _uuid_string(value: str | None) -> str | None:
    """Return UUID idempotency keys in a point-contract-friendly form."""
    if not value:
        return None
    try:
        return str(UUID(value))
    except (TypeError, ValueError):
        return None
