import httpx
import pytest

from app import main
from app.core.db import get_session
from app.main import create_app


class FakeSession:
    def __init__(self, fail: bool) -> None:
        self.fail = fail

    async def execute(self, *_: object) -> None:
        if self.fail:
            raise RuntimeError("db down")


async def _get(db_fails: bool, s3: str, monkeypatch: pytest.MonkeyPatch) -> httpx.Response:
    async def fake_s3(_: object) -> str:
        return s3

    monkeypatch.setattr(main, "_check_s3", fake_s3)
    app = create_app()

    async def fake_session():
        yield FakeSession(db_fails)

    app.dependency_overrides[get_session] = fake_session
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/health")


async def test_health_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    r = await _get(False, "ok", monkeypatch)
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok", "object_store": "ok"}


async def test_health_degraded_when_db_down(monkeypatch: pytest.MonkeyPatch) -> None:
    r = await _get(True, "ok", monkeypatch)
    assert r.status_code == 503
    assert r.json()["database"] == "error"


async def test_health_degraded_when_object_store_down(monkeypatch: pytest.MonkeyPatch) -> None:
    r = await _get(False, "error", monkeypatch)
    assert r.status_code == 503
    assert r.json()["object_store"] == "error"
