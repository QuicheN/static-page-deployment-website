import asyncio
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import boto3
import httpx
import structlog
from botocore.config import Config
from fastapi import Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware

from app.api import auth, events, hosts, repos, runs
from app.core.config import Settings, get_settings
from app.core.db import get_session
from app.core.logging import configure_logging
from app.core.security import (
    OAUTH_STATE_COOKIE,
    OAUTH_STATE_MAX_AGE_SECONDS,
    AuthNotConfiguredError,
    derive_key,
)
from app.integrations.github.client import GitHubClient
from app.storage.secrets import LazySecretStore

log = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    configure_logging()
    log.info("app_started")
    yield
    await app.state.host_http.aclose()


def create_app(settings: Settings | None = None, oauth_transport: Any | None = None) -> FastAPI:
    settings = settings or get_settings()
    app = FastAPI(title="Deployment assistant API", lifespan=lifespan)
    app.state.settings = settings
    app.state.oauth = auth.build_oauth(settings, oauth_transport)
    app.state.github = GitHubClient()
    app.state.host_http = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0))
    # An unset key is fine until someone uses it: sign-in endpoints report "not configured".
    app.state.secret_store = LazySecretStore(settings.secret_encryption_key)
    # Holds only the short-lived OAuth `state` during sign-in; our real session is separate.
    app.add_middleware(
        SessionMiddleware,
        secret_key=_oauth_state_key(settings),
        session_cookie=OAUTH_STATE_COOKIE,
        max_age=OAUTH_STATE_MAX_AGE_SECONDS,
        same_site="lax",
        https_only=settings.backend_url.startswith("https://"),
    )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        # The default response echoes the rejected input, which can be a pasted token.
        detail = [{"loc": e["loc"], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        return JSONResponse({"detail": detail}, status_code=422)

    app.include_router(auth.router)
    app.include_router(repos.router)
    app.include_router(hosts.router)
    app.include_router(runs.router)
    app.include_router(events.router)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[settings.frontend_url],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health(
        session: Annotated[AsyncSession, Depends(get_session)],
        settings: Annotated[Settings, Depends(get_settings)],
    ) -> JSONResponse:
        checks = {"database": await _check_db(session), "object_store": await _check_s3(settings)}
        ok = all(v == "ok" for v in checks.values())
        return JSONResponse({"status": "ok" if ok else "degraded", **checks}, 200 if ok else 503)

    return app


def _oauth_state_key(settings: Settings) -> str:
    try:
        return derive_key(settings.session_secret, "oauth-state")
    except AuthNotConfiguredError:
        return secrets.token_hex(32)  # unconfigured: sign-in is refused anyway


async def _check_db(session: AsyncSession) -> str:
    try:
        await session.execute(text("SELECT 1"))
        return "ok"
    except Exception:
        log.warning("health_db_failed", exc_info=True)
        return "error"


async def _check_s3(settings: Settings) -> str:
    def probe() -> None:
        client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint,
            aws_access_key_id=settings.s3_access_key,
            aws_secret_access_key=settings.s3_secret_key,
            region_name="us-east-1",
            config=Config(connect_timeout=3, read_timeout=3, retries={"max_attempts": 1}),
        )
        client.head_bucket(Bucket=settings.s3_bucket)

    try:
        await asyncio.to_thread(probe)
        return "ok"
    except Exception:
        log.warning("health_s3_failed", exc_info=True)
        return "error"


app = create_app()
