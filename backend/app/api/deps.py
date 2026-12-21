from typing import Annotated
from uuid import UUID

import httpx
from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings
from app.core.db import get_session, get_sessionmaker
from app.core.security import (
    SESSION_COOKIE,
    AuthNotConfiguredError,
    read_session,
)
from app.db.models import Run, User
from app.integrations.github.client import GitHubClient
from app.storage.artifacts import ArtifactStore
from app.storage.secrets import SecretStore

SessionDep = Annotated[AsyncSession, Depends(get_session)]
SessionMakerDep = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]


def api_error(status: int, code: str, message: str) -> HTTPException:
    """An error the UI can act on: a stable `code` to branch on and a `message` to show."""
    return HTTPException(status, detail={"code": code, "message": message})


def app_settings(request: Request) -> Settings:
    return request.app.state.settings


def secret_store(request: Request) -> SecretStore:
    return request.app.state.secret_store


def github_client(request: Request) -> GitHubClient:
    return request.app.state.github


def artifact_store(request: Request) -> ArtifactStore:
    store = getattr(request.app.state, "artifacts", None)
    if store is None:
        store = request.app.state.artifacts = ArtifactStore.from_settings(
            request.app.state.settings
        )
    return store


def host_http_client(request: Request) -> httpx.AsyncClient:
    """The shared HTTP client for host adapters. Tests replace `app.state.host_http`."""
    return request.app.state.host_http


SettingsDep = Annotated[Settings, Depends(app_settings)]
SecretsDep = Annotated[SecretStore, Depends(secret_store)]
GitHubDep = Annotated[GitHubClient, Depends(github_client)]
ArtifactsDep = Annotated[ArtifactStore, Depends(artifact_store)]


async def current_user(request: Request, session: SessionDep, settings: SettingsDep) -> User:
    """The signed-in user, or 401. Every endpoint that touches user data depends on this."""
    try:
        user_id = read_session(request.cookies.get(SESSION_COOKIE), settings.session_secret)
    except AuthNotConfiguredError as exc:
        raise HTTPException(503, "Sign-in is not configured on this server.") from exc
    user = await session.get(User, user_id) if user_id else None
    if user is None:
        raise HTTPException(401, "Not signed in.")
    return user


CurrentUser = Annotated[User, Depends(current_user)]


async def load_owned_run(session: AsyncSession, user: User, run_id: UUID) -> Run:
    """The run if it belongs to `user`. Someone else's run is reported as missing, so the API
    does not reveal which run ids exist."""
    run = await session.get(Run, run_id)
    if run is None or run.user_id != user.id:
        raise api_error(404, "run_not_found", "Run not found.")
    return run
