import pytest

from app.core.config import Settings


def test_env_overrides_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://x:y@db:5432/z")
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.com")
    s = Settings.model_validate({})
    assert s.database_url == "postgresql+asyncpg://x:y@db:5432/z"
    assert s.frontend_url == "https://app.example.com"
