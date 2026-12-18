import asyncio

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import models  # noqa: F401
from app.db.base import Base

EXPECTED_TABLES = {
    "users",
    "runs",
    "steps",
    "events",
    "approvals",
    "host_connections",
    "jobs",
    "analysis_cache",
}


def _config(url: str) -> Config:
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


async def _tables(url: str) -> set[str]:
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        names = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
    await engine.dispose()
    return names - {"alembic_version"}


async def _drift(url: str) -> list:
    engine = create_async_engine(url)
    async with engine.connect() as conn:
        diff = await conn.run_sync(
            lambda c: compare_metadata(MigrationContext.configure(c), Base.metadata)
        )
    await engine.dispose()
    return diff


def test_upgrade_and_downgrade_on_fresh_database(fresh_database_url: str) -> None:
    cfg = _config(fresh_database_url)
    command.upgrade(cfg, "head")
    assert asyncio.run(_tables(fresh_database_url)) == EXPECTED_TABLES
    command.downgrade(cfg, "base")
    assert asyncio.run(_tables(fresh_database_url)) == set()


def test_models_match_migrations(fresh_database_url: str) -> None:
    command.upgrade(_config(fresh_database_url), "head")
    assert asyncio.run(_drift(fresh_database_url)) == []
