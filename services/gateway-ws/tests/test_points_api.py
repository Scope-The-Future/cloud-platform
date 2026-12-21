from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api import routes
from app.core.errors import ApiError


class FakeRequest:
    def __init__(self) -> None:
        self.app = SimpleNamespace(
            state=SimpleNamespace(
                fleet_settings=SimpleNamespace(
                    dev_mode=False,
                    internal_token="internal-secret",
                )
            )
        )


class FakeResult:
    def __init__(self, points: list[SimpleNamespace]) -> None:
        self._points = points

    def scalars(self) -> list[SimpleNamespace]:
        return self._points


class FakeSession:
    def __init__(self, points: list[SimpleNamespace]) -> None:
        self._points = points
        self.statement = None

    async def execute(self, statement):
        self.statement = statement
        return FakeResult(self._points)


@pytest.mark.asyncio
async def test_points_route_returns_online_and_offline_active_points() -> None:
    online_id = uuid4()
    offline_id = uuid4()
    session = FakeSession(
        [
            SimpleNamespace(point_id=offline_id, is_online=False),
            SimpleNamespace(point_id=online_id, is_online=True),
        ]
    )

    response = await routes.list_points(
        FakeRequest(),
        "internal-secret",
        session,
    )

    assert [point.id for point in response.points] == [
        str(offline_id),
        str(online_id),
    ]
    assert [point.is_online for point in response.points] == [False, True]
    assert "points.status" in str(session.statement)


@pytest.mark.asyncio
async def test_points_route_requires_internal_token() -> None:
    session = FakeSession([])

    with pytest.raises(ApiError) as error:
        await routes.list_points(FakeRequest(), "wrong-token", session)

    assert error.value.status_code == 401
    assert session.statement is None
