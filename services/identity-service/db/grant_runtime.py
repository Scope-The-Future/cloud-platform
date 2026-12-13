"""Apply the fixed runtime-role grants after Alembic, using the migration identity."""
import asyncio
import sys
from pathlib import Path
import sqlparse
from sqlalchemy import text
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.config import read_secret, read_database_url
from app.db.database import build_engine


async def main() -> None:
    engine = build_engine(read_database_url())
    try:
        async with engine.begin() as connection:
            for statement in sqlparse.split(Path(__file__).with_name('grants.sql').read_text()):
                normalized = sqlparse.format(statement, strip_comments=True).strip().upper()
                if normalized not in {'BEGIN;', 'COMMIT;'}:
                    await connection.execute(text(statement))
    finally:
        await engine.dispose()


if __name__ == '__main__':
    asyncio.run(main())
