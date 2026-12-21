import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.config import get_settings

BACKEND_DIR = Path(__file__).resolve().parent.parent


def alembic_config(url: str) -> Config:
    """Alembic config for `url`, independent of the current working directory."""
    cfg = Config(str(BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    return cfg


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

    command.upgrade(alembic_config(fresh_database_url), "head")
    return fresh_database_url


@pytest.fixture
async def sessionmaker(migrated_database_url: str):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    engine = create_async_engine(migrated_database_url)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def artifact_store():
    """The real object store. Anything written under runs/<id>/ for ids in `.used` is removed."""
    from app.core.config import get_settings
    from app.storage.artifacts import ArtifactStore, make_s3_client

    settings = get_settings()
    client = make_s3_client(settings)
    store = ArtifactStore(client, settings.s3_bucket)
    used: list[uuid.UUID] = []
    store.used = used  # type: ignore[attr-defined]
    yield store
    for run_id in used:
        listing = client.list_objects_v2(Bucket=settings.s3_bucket, Prefix=f"runs/{run_id}/")
        for obj in listing.get("Contents", []):
            client.delete_object(Bucket=settings.s3_bucket, Key=obj["Key"])
