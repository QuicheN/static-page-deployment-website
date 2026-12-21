from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.db import get_session
from app.core.security import (
    SESSION_COOKIE,
    AuthNotConfiguredError,
    read_session,
)
from app.db.models import User
from app.integrations.github.client import GitHubClient
from app.storage.secrets import SecretStore

SessionDep = Annotated[AsyncSession, Depends(get_session)]


def app_settings(request: Request) -> Settings:
    return request.app.state.settings


def secret_store(request: Request) -> SecretStore:
    return request.app.state.secret_store


def github_client(request: Request) -> GitHubClient:
    return request.app.state.github


SettingsDep = Annotated[Settings, Depends(app_settings)]
SecretsDep = Annotated[SecretStore, Depends(secret_store)]
GitHubDep = Annotated[GitHubClient, Depends(github_client)]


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
