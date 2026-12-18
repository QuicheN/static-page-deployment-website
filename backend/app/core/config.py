from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """App settings, loaded from the environment and a `.env` file.

    Defaults for the database and object store match docker-compose.yml so local
    development works without a `.env`. Secrets have no usable defaults.
    """

    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"), env_file_encoding="utf-8", extra="ignore"
    )

    database_url: str = "postgresql+asyncpg://app:app@localhost:5432/app"

    s3_endpoint: str = "http://localhost:8333"
    s3_access_key: str = "localdev"
    s3_secret_key: str = "localdevsecret"
    s3_bucket: str = "artifacts"

    secret_encryption_key: str = ""
    session_secret: str = ""

    github_client_id: str = ""
    github_client_secret: str = ""

    frontend_url: str = "http://localhost:3000"
    backend_url: str = "http://localhost:8000"

    model_api_key: str = ""
    model_api_base_url: str = ""

    e2b_api_key: str = ""
    sandbox_provider: str = "local_docker"

    netlify_test_token: str = ""
    sentry_dsn: str = ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
