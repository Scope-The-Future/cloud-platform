from __future__ import annotations

from datetime import datetime, timezone
from typing import Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.models import (
    OnlineOrder,
    OnlineOrderItem,
    OnlineOrderItemModifier,
    OrderOutbox,
    OrderStatusHistory,
)


class OrderRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_for_update(self, order_id: UUID) -> OnlineOrder | None:
        result = await self._session.execute(
            select(OnlineOrder)
            .where(OnlineOrder.id == order_id)
            .options(
                selectinload(OnlineOrder.items).selectinload(
                    OnlineOrderItem.modifiers
                )
            )
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def get_by_local_order_id(
        self,
        point_id: str,
        local_order_id: str,
    ) -> OnlineOrder | None:
        result = await self._session.execute(
            select(OnlineOrder)
            .where(
                OnlineOrder.point_id == point_id,
                OnlineOrder.local_order_id == local_order_id,
            )
            .options(
                selectinload(OnlineOrder.items).selectinload(
                    OnlineOrderItem.modifiers
                )
            )
            .with_for_update()
        )
        return result.scalar_one_or_none()

    async def get(self, order_id: UUID) -> OnlineOrder | None:
        result = await self._session.execute(
            select(OnlineOrder)
            .where(OnlineOrder.id == order_id)
            .options(
                selectinload(OnlineOrder.items).selectinload(
                    OnlineOrderItem.modifiers
                )
            )
        )
        return result.scalar_one_or_none()

    async def get_by_idempotency(
        self,
        guest_id: str,
        idempotency_key: str,
    ) -> OnlineOrder | None:
        result = await self._session.execute(
            select(OnlineOrder)
            .where(
                OnlineOrder.guest_id == guest_id,
                OnlineOrder.idempotency_key == idempotency_key,
            )
            .options(
                selectinload(OnlineOrder.items).selectinload(
                    OnlineOrderItem.modifiers
                )
            )
        )
        return result.scalar_one_or_none()

    async def list_for_guest(
        self,
        guest_id: str,
        limit: int,
        offset: int,
    ) -> Sequence[OnlineOrder]:
        result = await self._session.execute(
            select(OnlineOrder)
            .where(OnlineOrder.guest_id == guest_id)
            .options(
                selectinload(OnlineOrder.items).selectinload(
                    OnlineOrderItem.modifiers
                )
            )
            .order_by(OnlineOrder.created_at.desc())
            .offset(offset)
            .limit(limit + 1)
        )
        return result.scalars().all()

    async def add(self, order: OnlineOrder) -> None:
        self._session.add(order)

    async def add_history(
        self,
        order: OnlineOrder,
        source: str,
        event_id: str | None = None,
    ) -> None:
        self._session.add(
            OrderStatusHistory(
                order_id=order.id,
                status=order.status,
                payment_status=order.payment_status,
                source=source,
                event_id=event_id,
                occurred_at=datetime.now(timezone.utc),
            )
        )

    async def history_event_exists(
        self,
        event_id: str,
    ) -> bool:
        result = await self._session.execute(
            select(OrderStatusHistory.id).where(
                OrderStatusHistory.event_id == event_id
            )
        )
        return result.scalar_one_or_none() is not None

    async def add_outbox(self, message: OrderOutbox) -> None:
        self._session.add(message)

    async def list_outbox(self) -> Sequence[OrderOutbox]:
        result = await self._session.execute(
            select(OrderOutbox).order_by(OrderOutbox.created_at.asc())
        )
        return result.scalars().all()

    async def list_due(self, current: datetime) -> Sequence[OnlineOrder]:
        result = await self._session.execute(
            select(OnlineOrder).where(
                OnlineOrder.status == "new",
                ((OnlineOrder.payment_status.in_(["pending", "failed"]))
                 & (OnlineOrder.pay_deadline < current))
                | ((OnlineOrder.payment_status == "paid")
                   & (OnlineOrder.confirm_deadline < current))
            ).with_for_update(skip_locked=True)
        )
        return result.scalars().all()

    async def claim_outbox(self, limit: int) -> list[OrderOutbox]:
        result = await self._session.execute(
            select(OrderOutbox)
            .where(OrderOutbox.published_at.is_(None))
            .order_by(OrderOutbox.created_at.asc())
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        return list(result.scalars().all())
