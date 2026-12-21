from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main
from app.core import service as service_module
from app.core.errors import ApiError
from app.db.database import get_database_session
from tests.test_booking_service import FakeRepository, FakeSession, make_table

INTERNAL_HEADERS = {"X-Internal-Token": "test-internal-token"}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch):
    FakeRepository.tables = {
        "point-1": {
            "1": make_table("1", 2),
            "2": make_table("2", 4),
        }
    }
    FakeRepository.reservations = {}
    monkeypatch.setattr(service_module, "BookingRepository", FakeRepository)
    monkeypatch.setattr("app.core.auth.INTERNAL_TOKEN", "test-internal-token")
    monkeypatch.setattr("app.core.auth.DEV_MODE", True)

    async def override_session():
        yield FakeSession()

    main.app.dependency_overrides[get_database_session] = override_session
    try:
        with TestClient(main.app) as test_client:
            yield test_client
    finally:
        main.app.dependency_overrides.clear()


def test_health_and_openapi(client: TestClient) -> None:
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json()["service"] == "booking-service"


def test_create_and_fetch_reservation(client: TestClient) -> None:
    from datetime import datetime, timedelta, timezone

    starts_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    operation_id = "11111111-1111-4111-8111-111111111111"
    payload = {
        "operationId": operation_id,
        "startsAt": starts_at,
        "durationMinutes": 90,
        "guestName": "Иван",
        "guestCount": 2,
    }
    headers = {"X-Guest-Id": "guest-1"}
    first = client.post(
        "/api/v1/points/point-1/tables/1/reservations",
        json=payload,
        headers=headers,
    )
    assert first.status_code == 201, first.text
    created = first.json()
    assert created["status"] == "confirmed"
    assert created["operation_id"] == operation_id

    repeat = client.post(
        "/api/v1/points/point-1/tables/1/reservations",
        json=payload,
        headers=headers,
    )
    assert repeat.status_code == 200
    assert repeat.json()["id"] == created["id"]

    fetched = client.get(
        f"/api/v1/reservations/{created['id']}", headers=headers
    )
    assert fetched.status_code == 200
    assert fetched.json()["id"] == created["id"]

    listed = client.get("/api/v1/reservations", headers=headers)
    assert listed.status_code == 200
    assert len(listed.json()["reservations"]) == 1


def test_public_create_requires_identity_and_operation_id(client: TestClient) -> None:
    from datetime import datetime, timedelta, timezone

    payload = {
        "startsAt": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        "duration_minutes": 90,
    }
    response = client.post(
        "/api/v1/points/point-1/tables/1/reservations", json=payload
    )
    assert response.status_code == 401

    response = client.post(
        "/api/v1/points/point-1/tables/1/reservations",
        json=payload,
        headers={"X-Guest-Id": "guest-1"},
    )
    assert response.status_code == 400

    response = client.post(
        "/api/v1/points/point-1/tables/1/reservations",
        json=payload,
        headers={
            "X-Guest-Id": "guest-1",
            "Idempotency-Key": "not-a-uuid",
        },
    )
    assert response.status_code == 400


def test_idempotency_key_header_is_accepted_and_checked(client: TestClient) -> None:
    from datetime import datetime, timedelta, timezone

    starts_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    operation_id = "22222222-2222-4222-8222-222222222222"
    payload = {"startsAt": starts_at, "duration_minutes": 60}
    response = client.post(
        "/api/v1/points/point-1/tables/1/reservations",
        json=payload,
        headers={
            "X-Guest-Id": "guest-1",
            "Idempotency-Key": operation_id,
        },
    )
    assert response.status_code == 201
    assert response.json()["operation_id"] == operation_id

    mismatch = client.post(
        "/api/v1/points/point-1/tables/1/reservations",
        json={**payload, "operation_id": "33333333-3333-4333-8333-333333333333"},
        headers={
            "X-Guest-Id": "guest-1",
            "Idempotency-Key": operation_id,
        },
    )
    assert mismatch.status_code == 400


def test_internal_api_requires_token_and_syncs_tables(client: TestClient) -> None:
    unauthorized = client.put(
        "/internal/v1/points/point-1/tables",
        json={"tables": [{"number": "10", "capacity": 4}]},
    )
    assert unauthorized.status_code == 401
    assert unauthorized.json()["error_code"] == "unauthorized"

    response = client.put(
        "/internal/v1/points/point-1/tables",
        json={"tables": [{"number": "10", "capacity": 4}]},
        headers=INTERNAL_HEADERS,
    )
    assert response.status_code == 200, response.text
    numbers = [table["table_number"] for table in response.json()["tables"]]
    assert "10" in numbers


def test_internal_status_flow_and_point_isolation(client: TestClient) -> None:
    from datetime import datetime, timedelta, timezone

    starts_at = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    operation_id = "44444444-4444-4444-8444-444444444444"
    created = client.post(
        "/internal/v1/points/point-1/tables/1/reservations",
        json={
            "operation_id": operation_id,
            "starts_at": starts_at,
            "duration_minutes": 60,
            "guest_count": 2,
        },
        headers=INTERNAL_HEADERS,
    )
    assert created.status_code == 201, created.text
    reservation_id = created.json()["id"]

    wrong_point = client.get(
        f"/internal/v1/points/point-2/reservations/{reservation_id}",
        headers=INTERNAL_HEADERS,
    )
    assert wrong_point.status_code == 404

    cancelled = client.post(
        f"/internal/v1/points/point-1/reservations/{reservation_id}/cancel",
        json={"reason": "test"},
        headers=INTERNAL_HEADERS,
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["status"] == "cancelled"
    assert cancelled.json()["cancel_reason"] == "test"

    cancelled_status = client.post(
        f"/internal/v1/points/point-1/reservations/{reservation_id}/status",
        json={"status": "Seated"},
        headers=INTERNAL_HEADERS,
    )
    assert cancelled_status.status_code == 409


def test_validation_errors_are_mapped_to_400(client: TestClient) -> None:
    response = client.get(
        "/api/v1/points/point-1/tables/1/availability?from=not-a-date&to=bad"
    )
    assert response.status_code == 400
    assert response.json()["error_code"] == "invalid_body"


def test_table_state_and_availability_routes(client: TestClient) -> None:
    state = client.get("/api/v1/points/point-1/tables/1/state")
    assert state.status_code == 200
    assert state.json()["occupancy"] == "free"

    from datetime import datetime, timedelta, timezone

    start = datetime.now(timezone.utc) + timedelta(hours=1)
    availability = client.get(
        "/api/v1/points/point-1/tables/1/availability",
        params={"from": start.isoformat(), "to": (start + timedelta(hours=1)).isoformat()},
    )
    assert availability.status_code == 200
    assert availability.json()["available"] is True


def test_api_error_handler_returns_details() -> None:
    from fastapi import FastAPI

    app = FastAPI()

    @app.get("/boom")
    async def boom():
        raise ApiError(409, "table_unavailable", "busy", conflict={"id": "1"})

    app.add_exception_handler(ApiError, main.api_error_handler)
    with TestClient(app) as test_client:
        response = test_client.get("/boom")
    assert response.status_code == 409
    assert response.json() == {
        "error_code": "table_unavailable",
        "message": "busy",
        "conflict": {"id": "1"},
    }
