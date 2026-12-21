"""GitHub sign-in. Tokens stay in the backend; the browser only gets a signed session cookie."""

from typing import Any

import structlog
from authlib.integrations.base_client.errors import OAuthError
from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app.api.deps import CurrentUser, GitHubDep, SecretsDep, SessionDep, SettingsDep
from app.core.config import Settings
from app.core.security import (
    SESSION_COOKIE,
    SESSION_MAX_AGE_SECONDS,
    AuthNotConfiguredError,
    issue_session,
)
from app.db.users import upsert_github_user
from app.integrations.errors import IntegrationError

log = structlog.get_logger()
router = APIRouter(tags=["auth"])

# Read-only: identity plus public repositories. Reading private repos would need the broader
# "repo" scope, which also grants write access; that comes later via a GitHub App.
GITHUB_SCOPE = "read:user"


def build_oauth(settings: Settings, transport: Any | None = None) -> OAuth:
    """`transport` lets tests replace the network (authlib uses httpx2, which respx cannot mock)."""
    client_kwargs: dict[str, Any] = {"scope": GITHUB_SCOPE}
    if transport is not None:
        client_kwargs["transport"] = transport
    oauth = OAuth()
    oauth.register(
        name="github",
        client_id=settings.github_client_id,
        client_secret=settings.github_client_secret,
        authorize_url="https://github.com/login/oauth/authorize",
        access_token_url="https://github.com/login/oauth/access_token",
        client_kwargs=client_kwargs,
    )
    return oauth


def _cookie_secure(settings: Settings) -> bool:
    return settings.backend_url.startswith("https://")


def _require_configured(settings: Settings) -> None:
    if not (settings.github_client_id and settings.github_client_secret):
        raise HTTPException(503, "GitHub sign-in is not configured on this server.")


def _frontend_redirect(settings: Settings, error: str | None = None) -> RedirectResponse:
    url = settings.frontend_url.rstrip("/") + "/"
    return RedirectResponse(f"{url}?auth_error={error}" if error else url, status_code=302)


@router.get("/auth/github/login")
async def login(request: Request, settings: SettingsDep) -> Response:
    _require_configured(settings)
    redirect_uri = f"{settings.backend_url.rstrip('/')}/auth/github/callback"
    return await request.app.state.oauth.github.authorize_redirect(request, redirect_uri)


@router.get("/auth/github/callback")
async def callback(
    request: Request,
    session: SessionDep,
    settings: SettingsDep,
    secrets: SecretsDep,
    github: GitHubDep,
) -> Response:
    _require_configured(settings)
    try:
        token = await request.app.state.oauth.github.authorize_access_token(request)
        access_token = token["access_token"]
    except (OAuthError, KeyError) as exc:
        log.info("oauth_callback_rejected", reason=type(exc).__name__, detail=str(exc)[:200])
        request.session.clear()
        return _frontend_redirect(settings, "denied")
    request.session.clear()  # the one-time OAuth state has served its purpose

    try:
        profile = await github.get_user(access_token)
        user = await upsert_github_user(
            session, secrets, int(profile["id"]), str(profile["login"]), access_token
        )
        await session.commit()
        cookie = issue_session(user.id, settings.session_secret)
    except IntegrationError as exc:
        log.warning("github_profile_failed", code=exc.code.value)
        return _frontend_redirect(settings, "github_unavailable")
    except AuthNotConfiguredError as exc:
        raise HTTPException(503, "Sign-in is not configured on this server.") from exc

    response = _frontend_redirect(settings)
    response.set_cookie(
        SESSION_COOKIE,
        cookie,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        samesite="lax",
        secure=_cookie_secure(settings),
        path="/",
    )
    log.info("user_signed_in", user_id=str(user.id))
    return response


class MeOut(BaseModel):
    id: str
    github_login: str


@router.get("/me", response_model=MeOut)
async def me(user: CurrentUser) -> MeOut:
    return MeOut(id=str(user.id), github_login=user.github_login)


@router.post("/auth/logout", status_code=204)
async def logout(response: Response, settings: SettingsDep) -> None:
    response.delete_cookie(
        SESSION_COOKIE, path="/", httponly=True, samesite="lax", secure=_cookie_secure(settings)
    )
