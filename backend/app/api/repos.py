"""GitHub repositories and branches of the signed-in user, for the repo picker."""

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from app.api.deps import (
    CurrentUser,
    GitHubDep,
    SecretsDep,
    SessionDep,
    api_error,
)
from app.db.users import get_github_token
from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.integrations.github.client import is_valid_repo_name

router = APIRouter(tags=["repos"])


class RepoOut(BaseModel):
    full_name: str
    default_branch: str
    private: bool
    description: str | None


class BranchOut(BaseModel):
    name: str
    sha: str


def github_http_error(exc: IntegrationError) -> HTTPException:
    """Turn a GitHub integration error into an HTTP error with a stable code."""
    match exc.code:
        case IntegrationErrorCode.AUTH_EXPIRED:
            return api_error(401, "github_auth_expired", str(exc))
        case IntegrationErrorCode.RATE_LIMITED | IntegrationErrorCode.QUOTA_EXCEEDED:
            error = api_error(429, "github_rate_limited", str(exc))
            if exc.retry_after_seconds is not None:
                error.headers = {"Retry-After": str(int(exc.retry_after_seconds) + 1)}
            return error
        case IntegrationErrorCode.INVALID_CONFIG:
            return api_error(404, "github_not_found", str(exc))
        case _:
            return api_error(502, "github_unavailable", "GitHub is not responding. Try again.")


async def _token(session: SessionDep, secrets: SecretsDep, user: CurrentUser) -> str:
    token = await get_github_token(session, secrets, user.id)
    if token is None:
        raise api_error(401, "github_auth_expired", "Sign in with GitHub again.")
    return token


@router.get("/repos", response_model=list[RepoOut])
async def list_repos(
    user: CurrentUser, session: SessionDep, secrets: SecretsDep, github: GitHubDep
) -> list[RepoOut]:
    token = await _token(session, secrets, user)
    try:
        repos = await github.list_repos(token)
    except IntegrationError as exc:
        raise github_http_error(exc) from exc
    return [
        RepoOut(
            full_name=r.full_name,
            default_branch=r.default_branch,
            private=r.private,
            description=r.description,
        )
        for r in repos
    ]


@router.get("/repos/{owner}/{repo}/branches", response_model=list[BranchOut])
async def list_branches(
    owner: str,
    repo: str,
    user: CurrentUser,
    session: SessionDep,
    secrets: SecretsDep,
    github: GitHubDep,
) -> list[BranchOut]:
    full_name = f"{owner}/{repo}"
    if not is_valid_repo_name(full_name):
        raise api_error(404, "github_not_found", "No such repository.")
    token = await _token(session, secrets, user)
    try:
        branches = await github.list_branches(token, full_name)
    except IntegrationError as exc:
        raise github_http_error(exc) from exc
    return [BranchOut(name=b.name, sha=b.sha) for b in branches]
