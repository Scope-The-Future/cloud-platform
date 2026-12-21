from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest

from app.core import service as service_module
from app.core.errors import ApiError
from app.core.service import (
    ALLOWED_TRANSITIONS,
    BookingService,
    now,
    serialize_reservation,
)


class FakeSession:
    def __init__(self) -> None:
        self.commits = 0
        self.rollbacks = 0

    def add(self, item: object) -> None:
        return None

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        self.rollbacks += 1

    @asynccontextmanager
    async def begin(self):
        try:
            yield
            self.commits += 1
        except BaseException:
            self.rollbacks += 1
            raise


class FakeRepository:
    """In-memory equivalent of BookingRepository for service tests."""

    tables: dict[str, dict[str, object]] = {}
    reservations: dict[UUID, object] = {}

    def __init__(self, _: FakeSession) -> None:
        pass

    async def get_table_by_number(
        self,
        point_id: str,
        number: str,
        *,
        for_update: bool = False,
    ):
        return self.tables.get(point_id, {}).get(number)

    async def get_table_by_id(self, table_id: UUID):
        for tables in self.tables.values():
            for table in tables.values():
                if table.id == table_id:
                    return table
        return None

    async def list_tables(self, point_id: str):
        return sorted(
            self.tables.get(point_id, {}).values(),
            key=lambda table: table.number,
        )

    def _find_table(self, table_id: UUID):
        for tables in self.tables.values():
            for table in tables.values():
                if table.id == table_id:
                    return table
        return None

    async def get_reservation_with_table(
        self,
        reservation_id: UUID,
        *,
        for_update: bool = False,
    ):
        reservation = self.reservations.get(reservation_id)
        if reservation is None:
            return None
        return reservation, self._find_table(reservation.table_id)

    async def get_by_point_reservation_id(
        self,
        point_id: str,
        point_reservation_id: str,
        *,
        for_update: bool = False,
    ):
        for reservation in self.reservations.values():
            if (
                reservation.point_id == point_id
                and getattr(reservation, "point_reservation_id", None)
                == point_reservation_id
            ):
                return reservation, self._find_table(reservation.table_id)
        return None

    async def get_by_operation(self, point_id: str, operation_id: UUID):
        for reservation in self.reservations.values():
            if (
                reservation.point_id == point_id
                and reservation.operation_id == operation_id
            ):
                return reservation, self._find_table(reservation.table_id)
        return None

    async def find_overlap(
        self,
        table_id: UUID,
        starts_at: datetime,
        ends_at: datetime,
    ):
        matches = [
            reservation
            for reservation in self.reservations.values()
            if reservation.table_id == table_id
            and reservation.status in ("confirmed", "seated")
            and reservation.starts_at < ends_at
            and starts_at < reservation.ends_at
        ]
        matches.sort(key=lambda reservation: reservation.starts_at)
        return matches[0] if matches else None

    async def find_active(self, table_id: UUID, moment: datetime):
        matches = [
            reservation
            for reservation in self.reservations.values()
            if reservation.table_id == table_id
            and reservation.status in ("confirmed", "seated")
            and reservation.starts_at <= moment < reservation.ends_at
        ]
        matches.sort(key=lambda reservation: reservation.starts_at)
        return matches[0] if matches else None

    async def find_next(self, table_id: UUID, moment: datetime):
        matches = [
            reservation
            for reservation in self.reservations.values()
            if reservation.table_id == table_id
            and reservation.status == "confirmed"
            and reservation.starts_at > moment
        ]
        matches.sort(key=lambda reservation: reservation.starts_at)
        return matches[0] if matches else None

    async def list_reservations(
        self,
        table_id: UUID,
        starts_from: datetime | None,
        starts_to: datetime | None,
    ):
        matches = [
            reservation
            for reservation in self.reservations.values()
            if reservation.table_id == table_id
            and (starts_from is None or reservation.ends_at > starts_from)
            and (starts_to is None or reservation.starts_at < starts_to)
        ]
        matches.sort(key=lambda reservation: reservation.starts_at)
        return matches

    async def list_guest_reservations(
        self,
        guest_id: str,
        limit: int,
        offset: int,
    ):
        rows = [
            (reservation, self._find_table(reservation.table_id))
            for reservation in self.reservations.values()
            if reservation.guest_id == guest_id
        ]
        rows.sort(key=lambda row: (row[0].created_at, row[0].id), reverse=True)
        return rows[offset : offset + limit + 1]

    def add_table(self, table: object) -> None:
        self.tables.setdefault(table.point_id, {})[table.number] = table

    def add_reservation(self, reservation: object) -> None:
        self.reservations[reservation.id] = reservation


from types import SimpleNamespace  # noqa: E402


def make_table(number: str, capacity: int, point_id: str = "point-1"):
    return SimpleNamespace(
        id=uuid4(),
        point_id=point_id,
        number=number,
        capacity=capacity,
        created_at=now(),
        updated_at=now(),
    )


@pytest.fixture(autouse=True)
def fake_repository(monkeypatch: pytest.MonkeyPatch):
    FakeRepository.tables = {}
    FakeRepository.reservations = {}
    monkeypatch.setattr(service_module, "BookingRepository", FakeRepository)
    yield FakeRepository


@pytest.fixture
def service() -> BookingService:
    FakeRepository.tables = {
        "point-1": {
            "1": make_table("1", 2),
            "2": make_table("2", 4),
            "3": make_table("3", 6),
        }
    }
    return BookingService(FakeSession())


def seed_reservation(
    table_id: UUID,
    starts_at: datetime,
    duration_minutes: int = 90,
    *,
    status: str = "confirmed",
    user_operation_id: UUID | None = None,
):
    created = now()
    reservation = SimpleNamespace(
        id=uuid4(),
        point_id="point-1",
        table_id=table_id,
        guest_id=None,
        starts_at=starts_at,
        ends_at=starts_at + timedelta(minutes=duration_minutes),
        duration_minutes=duration_minutes,
        status=status,
        guest_name=None,
        guest_count=None,
        phone=None,
        notes=None,
        operation_id=user_operation_id or uuid4(),
        request_hash=None,
        created_at=created,
        updated_at=created,
        ended_at=None,
        cancel_reason=None,
    )
    FakeRepository.reservations[reservation.id] = reservation
    return reservation


def table_id(service: BookingService, number: str) -> UUID:
    return service._repository.tables["point-1"][number].id


# ----------------- Reserve -----------------


@pytest.mark.asyncio
async def test_reserve_happy_path_returns_201_confirmed(service: BookingService) -> None:
    start = now() + timedelta(minutes=30)
    result, status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=uuid4(),
        starts_at=start,
        duration_minutes=90,
        guest_id="guest-1",
        guest_name="Иван",
        guest_count=2,
    )
    assert status == 201
    assert result["status"] == "confirmed"
    assert result["table_number"] == "1"
    assert result["table_capacity"] == 2
    assert result["duration_minutes"] == 90
    assert result["guest_name"] == "Иван"
    assert result["guest_count"] == 2
    assert result["ends_at"] == (start + timedelta(minutes=90)).isoformat()


@pytest.mark.asyncio
async def test_reserve_duration_bounds(service: BookingService) -> None:
    start = now() + timedelta(minutes=30)
    for duration in (30, 59, 721, 900):
        with pytest.raises(ApiError) as error:
            await service.create_reservation(
                "point-1",
                "1",
                operation_id=uuid4(),
                starts_at=start,
                duration_minutes=duration,
            )
        assert error.value.status_code == 400
    for duration in (60, 720):
        _, status = await service.create_reservation(
            "point-1",
            "1",
            operation_id=uuid4(),
            starts_at=start,
            duration_minutes=duration,
        )
        assert status == 201
        FakeRepository.reservations.clear()


@pytest.mark.asyncio
async def test_reserve_past_start_returns_400(service: BookingService) -> None:
    with pytest.raises(ApiError) as error:
        await service.create_reservation(
            "point-1",
            "1",
            operation_id=uuid4(),
            starts_at=now() - timedelta(minutes=5),
            duration_minutes=90,
        )
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_reserve_empty_operation_id_returns_400(service: BookingService) -> None:
    with pytest.raises(ApiError) as error:
        await service.create_reservation(
            "point-1",
            "1",
            operation_id=UUID(int=0),
            starts_at=now() + timedelta(minutes=30),
            duration_minutes=90,
        )
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_reserve_overlap_returns_409_with_conflict(service: BookingService) -> None:
    start = now() + timedelta(minutes=30)
    seed_reservation(table_id(service, "1"), start, 90)
    with pytest.raises(ApiError) as error:
        await service.create_reservation(
            "point-1",
            "1",
            operation_id=uuid4(),
            starts_at=start + timedelta(minutes=30),
            duration_minutes=60,
        )
    assert error.value.status_code == 409
    assert error.value.error_code == "table_unavailable"
    assert "conflict" in error.value.details


@pytest.mark.asyncio
async def test_reserve_adjacent_window_is_allowed(service: BookingService) -> None:
    start = now() + timedelta(minutes=30)
    seed_reservation(table_id(service, "1"), start, 90)
    _, status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=uuid4(),
        starts_at=start + timedelta(minutes=90),
        duration_minutes=60,
    )
    assert status == 201


@pytest.mark.asyncio
async def test_reserve_cancelled_and_completed_do_not_block(
    service: BookingService,
) -> None:
    start = now() + timedelta(minutes=30)
    seed_reservation(table_id(service, "1"), start, 90, status="cancelled")
    seed_reservation(table_id(service, "1"), start, 90, status="completed")
    _, status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=uuid4(),
        starts_at=start,
        duration_minutes=90,
    )
    assert status == 201


@pytest.mark.asyncio
async def test_reserve_idempotent_repeat_returns_200_same_id(
    service: BookingService,
) -> None:
    operation_id = uuid4()
    start = now() + timedelta(minutes=30)
    first, first_status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=operation_id,
        starts_at=start,
        duration_minutes=90,
    )
    second, second_status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=operation_id,
        starts_at=start,
        duration_minutes=90,
    )
    assert first_status == 201
    assert second_status == 200
    assert first["id"] == second["id"]
    reservations = await service._repository.list_reservations(
        table_id(service, "1"), None, None
    )
    assert len(reservations) == 1


@pytest.mark.asyncio
async def test_reserve_same_operation_id_with_other_payload_is_conflict(
    service: BookingService,
) -> None:
    operation_id = uuid4()
    start = now() + timedelta(minutes=30)
    await service.create_reservation(
        "point-1",
        "1",
        operation_id=operation_id,
        starts_at=start,
        duration_minutes=90,
    )
    with pytest.raises(ApiError) as error:
        await service.create_reservation(
            "point-1",
            "2",
            operation_id=operation_id,
            starts_at=start,
            duration_minutes=90,
        )
    assert error.value.status_code == 409
    assert error.value.error_code == "idempotency_conflict"


@pytest.mark.asyncio
async def test_reserve_table_not_found(service: BookingService) -> None:
    with pytest.raises(ApiError) as error:
        await service.create_reservation(
            "point-1",
            "999",
            operation_id=uuid4(),
            starts_at=now() + timedelta(minutes=30),
            duration_minutes=90,
        )
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_reserve_guest_count_exceeds_capacity(service: BookingService) -> None:
    with pytest.raises(ApiError) as error:
        await service.create_reservation(
            "point-1",
            "1",
            operation_id=uuid4(),
            starts_at=now() + timedelta(minutes=30),
            duration_minutes=90,
            guest_count=5,
        )
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_reserve_other_point_does_not_see_table(service: BookingService) -> None:
    with pytest.raises(ApiError) as error:
        await service.create_reservation(
            "point-2",
            "1",
            operation_id=uuid4(),
            starts_at=now() + timedelta(minutes=30),
            duration_minutes=90,
        )
    assert error.value.status_code == 404


# ----------------- Cancel -----------------


@pytest.mark.asyncio
async def test_cancel_confirmed_returns_cancelled_with_reason(
    service: BookingService,
) -> None:
    reservation = seed_reservation(table_id(service, "1"), now() + timedelta(minutes=30))
    result = await service.cancel_reservation(
        reservation.id, point_id="point-1", reason="guest cancel"
    )
    assert result["status"] == "cancelled"
    assert result["cancel_reason"] == "guest cancel"
    assert result["ended_at"] is not None


@pytest.mark.asyncio
async def test_cancel_not_found(service: BookingService) -> None:
    with pytest.raises(ApiError) as error:
        await service.cancel_reservation(uuid4())
    assert error.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,error_code",
    [
        ("cancelled", "already_cancelled"),
        ("seated", "invalid_state"),
        ("completed", "invalid_state"),
        ("no_show", "invalid_state"),
    ],
)
async def test_cancel_rejects_non_cancellable_statuses(
    service: BookingService,
    status: str,
    error_code: str,
) -> None:
    reservation = seed_reservation(
        table_id(service, "1"), now() + timedelta(minutes=30), status=status
    )
    with pytest.raises(ApiError) as error:
        await service.cancel_reservation(reservation.id)
    assert error.value.status_code == 409
    assert error.value.error_code == error_code


@pytest.mark.asyncio
async def test_cancel_frees_table_for_overlapping_reserve(
    service: BookingService,
) -> None:
    start = now() + timedelta(minutes=30)
    reservation = seed_reservation(table_id(service, "1"), start)
    await service.cancel_reservation(reservation.id)
    _, status = await service.create_reservation(
        "point-1",
        "1",
        operation_id=uuid4(),
        starts_at=start,
        duration_minutes=90,
    )
    assert status == 201


@pytest.mark.asyncio
async def test_cancel_rejects_foreign_guest(service: BookingService) -> None:
    reservation = seed_reservation(table_id(service, "1"), now() + timedelta(minutes=30))
    reservation.guest_id = "guest-1"
    with pytest.raises(ApiError) as error:
        await service.cancel_reservation(reservation.id, guest_id="guest-2")
    assert error.value.status_code == 403


# ----------------- Availability -----------------


@pytest.mark.asyncio
async def test_availability_free_table(service: BookingService) -> None:
    start = now() + timedelta(minutes=30)
    result = await service.check_availability(
        "point-1", "1", start, start + timedelta(minutes=90)
    )
    assert result["available"] is True
    assert result["conflict"] is None


@pytest.mark.asyncio
async def test_availability_overlap_reports_conflict(service: BookingService) -> None:
    start = now() + timedelta(minutes=30)
    seed_reservation(table_id(service, "1"), start, 90)
    result = await service.check_availability(
        "point-1",
        "1",
        start + timedelta(minutes=30),
        start + timedelta(minutes=90),
    )
    assert result["available"] is False
    assert result["conflict"] is not None


@pytest.mark.asyncio
async def test_availability_invalid_range_and_missing_table(
    service: BookingService,
) -> None:
    start = now() + timedelta(minutes=60)
    with pytest.raises(ApiError) as error:
        await service.check_availability(
            "point-1", "1", start, start - timedelta(minutes=30)
        )
    assert error.value.status_code == 400
    with pytest.raises(ApiError) as error:
        await service.check_availability(
            "point-1", "999", start, start + timedelta(minutes=60)
        )
    assert error.value.status_code == 404


# ----------------- Table state -----------------


@pytest.mark.asyncio
async def test_state_free_table(service: BookingService) -> None:
    result = await service.get_table_state("point-1", "1", now())
    assert result["occupancy"] == "free"
    assert result["active_reservation"] is None


@pytest.mark.asyncio
async def test_state_confirmed_and_seated_occupancy(service: BookingService) -> None:
    moment = now()
    confirmed = seed_reservation(
        table_id(service, "1"), moment - timedelta(minutes=10), 90
    )
    seed_reservation(
        table_id(service, "2"),
        moment - timedelta(minutes=10),
        90,
        status="seated",
    )
    result = await service.list_tables("point-1", moment)
    by_number = {table["table_number"]: table for table in result}
    assert by_number["1"]["occupancy"] == "reserved"
    assert by_number["1"]["active_reservation"]["id"] == str(confirmed.id)
    assert by_number["2"]["occupancy"] == "seated"
    assert by_number["3"]["occupancy"] == "free"


@pytest.mark.asyncio
async def test_state_future_confirmed_shows_next(service: BookingService) -> None:
    moment = now()
    future = moment + timedelta(minutes=60)
    seed_reservation(table_id(service, "1"), future, 90)
    result = await service.get_table_state("point-1", "1", moment)
    assert result["occupancy"] == "free"
    assert result["active_reservation"] is None
    assert result["next_reservation"]["starts_at"] == future.isoformat()


# ----------------- Status -----------------


@pytest.mark.asyncio
async def test_status_transitions(service: BookingService) -> None:
    reservation = seed_reservation(table_id(service, "1"), now() + timedelta(minutes=30))
    seated = await service.set_status(reservation.id, "Seated", point_id="point-1")
    assert seated["status"] == "seated"
    completed = await service.set_status(reservation.id, "completed", point_id="point-1")
    assert completed["status"] == "completed"
    assert completed["ended_at"] is not None


@pytest.mark.asyncio
async def test_status_confirmed_to_no_show_and_aliases(service: BookingService) -> None:
    reservation = seed_reservation(table_id(service, "1"), now() + timedelta(minutes=30))
    for alias in ("NoShow", "no-show", "noshow", 3):
        result = await service.set_status(reservation.id, alias)
        assert result["status"] == "no_show"
        reservation.status = "confirmed"
        reservation.ended_at = None


@pytest.mark.asyncio
async def test_status_idempotent_and_invalid(service: BookingService) -> None:
    reservation = seed_reservation(table_id(service, "1"), now() + timedelta(minutes=30))
    same = await service.set_status(reservation.id, "Confirmed")
    assert same["status"] == "confirmed"
    with pytest.raises(ApiError) as error:
        await service.set_status(reservation.id, "Completed")
    assert error.value.status_code == 409
    assert error.value.error_code == "invalid_state"
    with pytest.raises(ApiError) as error:
        await service.set_status(reservation.id, "unknown")
    assert error.value.status_code == 400


@pytest.mark.asyncio
async def test_cancelled_status_cannot_change(service: BookingService) -> None:
    reservation = seed_reservation(
        table_id(service, "1"),
        now() + timedelta(minutes=30),
        status="cancelled",
    )
    with pytest.raises(ApiError) as error:
        await service.set_status(reservation.id, "Seated")
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_allowed_transitions_matrix_is_explicit() -> None:
    assert ALLOWED_TRANSITIONS == {
        ("confirmed", "seated"),
        ("seated", "completed"),
        ("confirmed", "no_show"),
    }


# ----------------- List / get -----------------


@pytest.mark.asyncio
async def test_list_reservations_sorted_and_filtered_by_window(
    service: BookingService,
) -> None:
    moment = now()
    later = seed_reservation(table_id(service, "1"), moment + timedelta(minutes=180), 90)
    early = seed_reservation(table_id(service, "1"), moment + timedelta(minutes=60), 60)
    seed_reservation(table_id(service, "2"), moment + timedelta(minutes=60), 90)
    items = await service.list_reservations("point-1", "1", None, None)
    assert [item["id"] for item in items] == [str(early.id), str(later.id)]
    window = await service.list_reservations(
        "point-1",
        "1",
        moment + timedelta(minutes=90),
        moment + timedelta(minutes=150),
    )
    assert [item["id"] for item in window] == [str(early.id)]


@pytest.mark.asyncio
async def test_get_reservation_guest_and_point_checks(service: BookingService) -> None:
    reservation = seed_reservation(table_id(service, "1"), now() + timedelta(minutes=30))
    reservation.guest_id = "guest-1"
    result = await service.get_reservation(reservation.id, guest_id="guest-1")
    assert result["id"] == str(reservation.id)
    with pytest.raises(ApiError) as error:
        await service.get_reservation(reservation.id, guest_id="guest-2")
    assert error.value.status_code == 403
    with pytest.raises(ApiError) as error:
        await service.get_reservation(reservation.id, point_id="point-2")
    assert error.value.status_code == 404
    with pytest.raises(ApiError) as error:
        await service.get_reservation(uuid4())
    assert error.value.status_code == 404


@pytest.mark.asyncio
async def test_list_guest_reservations_pagination(service: BookingService) -> None:
    created = now()
    for index in range(3):
        reservation = seed_reservation(
            table_id(service, "1"),
            created + timedelta(hours=index + 1),
        )
        reservation.guest_id = "guest-1"
        reservation.created_at = created + timedelta(seconds=index)
    page = await service.list_guest_reservations("guest-1", limit=2, offset=0)
    assert len(page["reservations"]) == 2
    assert page["next_cursor"] == "2"
    last_page = await service.list_guest_reservations("guest-1", limit=2, offset=2)
    assert len(last_page["reservations"]) == 1
    assert last_page["next_cursor"] is None


# ----------------- Table sync -----------------


@pytest.mark.asyncio
async def test_sync_tables_upserts_by_number_and_id(service: BookingService) -> None:
    tables = fake_repository_tables = FakeRepository.tables["point-1"]
    existing_id = tables["1"].id
    result = await service.sync_tables(
        "point-1",
        [
            SimpleNamespace(number="1", capacity=3, id=existing_id),
            SimpleNamespace(number="4", capacity=8, id=None),
        ],
    )
    by_number = {table["table_number"]: table for table in result["tables"]}
    assert by_number["1"]["id"] == str(existing_id)
    assert by_number["1"]["capacity"] == 3
    assert "4" in by_number
    assert fake_repository_tables["2"].number == "2"


@pytest.mark.asyncio
async def test_sync_tables_creates_new_table_with_supplied_id(
    service: BookingService,
) -> None:
    supplied_id = uuid4()
    result = await service.sync_tables(
        "point-2",
        [SimpleNamespace(id=supplied_id, number="10", capacity=4)],
    )
    assert result["tables"][0]["id"] == str(supplied_id)


@pytest.mark.asyncio
async def test_sync_tables_validates_input(service: BookingService) -> None:
    for items in (
        [SimpleNamespace(number="", capacity=2, id=None)],
        [SimpleNamespace(number="1", capacity=0, id=None)],
        [
            SimpleNamespace(number="1", capacity=2, id=None),
            SimpleNamespace(number="1", capacity=3, id=None),
        ],
    ):
        with pytest.raises(ApiError) as error:
            await service.sync_tables("point-1", items)
        assert error.value.status_code == 400


def test_serialize_reservation_is_json_friendly() -> None:
    table = SimpleNamespace(id=uuid4(), number="1", capacity=4)
    reservation = SimpleNamespace(
        id=uuid4(),
        point_id="point-1",
        table_id=table.id,
        guest_id=None,
        starts_at=now(),
        ends_at=now() + timedelta(hours=1),
        duration_minutes=60,
        status="confirmed",
        guest_name=None,
        guest_count=2,
        phone=None,
        notes=None,
        operation_id=uuid4(),
        created_at=now(),
        updated_at=now(),
        ended_at=None,
        cancel_reason=None,
    )
    payload = serialize_reservation(reservation, table)
    assert payload["restaurant_table_id"] == str(table.id)
    assert payload["table_number"] == "1"
    assert payload["table_capacity"] == 4
