"""SQLAlchemy repository implementations."""

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Point
from app.core.errors import ApiError


class PointRepository:
    """Database operations for restaurant points."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, point: Point) -> None:
        self._session.add(point)
        try:
            await self._session.flush()
        except IntegrityError as error:
            raise ApiError(409, "already_exists", "точка с таким наименованием и адресом уже есть") from error

    async def get_for_update(self, point_id) -> Point | None:
        result = await self._session.execute(
            select(Point).where(Point.point_id == point_id).with_for_update()
        )
        return result.scalar_one_or_none()

    async def get_used_vpn_ips(self) -> set[str]:
        result = await self._session.execute(
            select(func.host(Point.vpn_ip)).where(Point.vpn_ip.is_not(None))
        )
        return {row[0] for row in result.all()}
