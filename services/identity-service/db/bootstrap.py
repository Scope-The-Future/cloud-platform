"""Bootstrap migrated identity DB; never print credentials or reset passwords."""

import asyncio
import os
import sys
from pathlib import Path

from argon2 import PasswordHasher

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import read_secret, read_database_url
from app.core.bootstrap import BootstrapService
from app.core.errors import IdentityError
from app.db.database import build_engine, build_session_factory
from app.infrastructure.unit_of_work import UnitOfWork


async def main() -> None:
    engine = build_engine(read_database_url())
    try:
        async with build_session_factory(engine)() as session:
            created = await BootstrapService(UnitOfWork(session), PasswordHasher().hash).create_admin(
                read_secret('IDENTITY_ADMIN_LOGIN'), read_secret('IDENTITY_ADMIN_PASSWORD'),
            )
        if created:
            print('Catalog and administrator created. MFA enrollment is required before privileged access.')
        else:
            print('Admin already exists; password and assignments unchanged.')
    finally:
        await engine.dispose()


if __name__ == '__main__':
    try:
        asyncio.run(main())
    except IdentityError as error:
        # Do not let a driver's chained traceback print bound credentials.
        raise SystemExit(str(error)) from None
