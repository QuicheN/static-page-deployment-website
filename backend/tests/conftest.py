import asyncio
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings


def _admin_url() -> str:
    return get_settings().database_url


@pytest.fixture
def fresh_database_url() -> Iterator[str]:
    """A brand-new empty database on the configured Postgres server, dropped afterwards."""
    name = f"test_{uuid.uuid4().hex[:12]}"

    async def run(sql: str) -> None:
        engine = create_async_engine(_admin_url(), isolation_level="AUTOCOMMIT")
        async with engine.connect() as conn:
            await conn.execute(text(sql))
        await engine.dispose()

    asyncio.run(run(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(_admin_url()).set(database=name).render_as_string(hide_password=False)
    finally:
        asyncio.run(run(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))


@pytest.fixture
def migrated_database_url(fresh_database_url: str) -> str:
    from alembic import command
    from alembic.config import Config

    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", fresh_database_url.replace("%", "%%"))
    command.upgrade(cfg, "head")
    return fresh_database_url


@pytest.fixture
async def sessionmaker(migrated_database_url: str):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    engine = create_async_engine(migrated_database_url)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()
