from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from app.core.service import BookingService
from app.db.database import session_factory

log = logging.getLogger(__name__)

RESERVATION_EVENT_TYPE = "reservation.status_changed"


def _parse_occurred_at(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


async def handle_point_event(event: dict[str, Any]) -> None:
    """Apply a gateway-ws ``point.*`` event to the booking database.

    ``reservation.status_changed`` carries the point-side reservation id
    (stored in ``reservations.point_reservation_id``); events for reservations
    that were created outside the cloud (or belong to another service) are
    ignored.
    """
    event_type = str(event.get("event_type") or "")
    if event_type != RESERVATION_EVENT_TYPE:
        log.debug("ignoring point event type=%s", event_type)
        return
    point_id = str(event.get("point_id") or "")
    reservation_id = str(event.get("reservation_id") or "")
    new_status = event.get("new_status")
    if not point_id or not reservation_id or not new_status:
        log.warning(
            "ignoring %s without point_id/reservation_id/new_status",
            event_type,
        )
        return
    async with session_factory() as session:
        applied = await BookingService(session).apply_point_reservation_status(
            point_id=point_id,
            point_reservation_id=reservation_id,
            status=new_status,
            old_status=event.get("old_status"),
            reason=event.get("reason"),
            occurred_at=_parse_occurred_at(event.get("at")),
        )
    if not applied:
        log.debug(
            "point=%s reservation=%s is not tracked in the cloud; event %s skipped",
            point_id,
            reservation_id,
            new_status,
        )
