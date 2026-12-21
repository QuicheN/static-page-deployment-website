"""A small GitHub REST client: list repos and branches, resolve a branch to a commit SHA.

The user's OAuth token is passed per call and never stored on the client or logged.
"""

import re
import time
from dataclasses import dataclass
from urllib.parse import quote

import httpx

from app.integrations.errors import IntegrationError, IntegrationErrorCode

API_BASE = "https://api.github.com"
_FULL_NAME = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_MAX_PAGES = 5  # 500 items: plenty for a picker, and bounds the work per request


@dataclass(frozen=True)
class Repo:
    full_name: str
    default_branch: str
    private: bool
    description: str | None


@dataclass(frozen=True)
class Branch:
    name: str
    sha: str


def is_valid_repo_name(full_name: str) -> bool:
    return bool(_FULL_NAME.match(full_name)) and ".." not in full_name


def is_valid_sha(value: str) -> bool:
    return bool(_SHA.match(value))


class GitHubClient:
    def __init__(self, http: httpx.AsyncClient | None = None, api_base: str = API_BASE) -> None:
        self._http = http or httpx.AsyncClient(timeout=15.0)
        self._base = api_base.rstrip("/")

    async def aclose(self) -> None:
        await self._http.aclose()

    async def get_user(self, token: str) -> dict:
        response = await self._request(token, "GET", "/user")
        return response.json()

    async def list_repos(self, token: str) -> list[Repo]:
        items = await self._paginate(
            token,
            "/user/repos",
            {"sort": "updated", "per_page": "100", "affiliation": "owner,collaborator"},
        )
        return [
            Repo(
                full_name=i["full_name"],
                default_branch=i.get("default_branch") or "main",
                private=bool(i.get("private")),
                description=i.get("description"),
            )
            for i in items
        ]

    async def list_branches(self, token: str, repo_full_name: str) -> list[Branch]:
        _require_repo(repo_full_name)
        items = await self._paginate(
            token, f"/repos/{repo_full_name}/branches", {"per_page": "100"}
        )
        return [Branch(name=i["name"], sha=i["commit"]["sha"]) for i in items]

    async def resolve_branch(self, token: str, repo_full_name: str, branch: str) -> str:
        """The commit SHA a branch points at right now. Pin the run to this value."""
        _require_repo(repo_full_name)
        if not branch or branch.startswith("-") or ".." in branch:
            raise IntegrationError(IntegrationErrorCode.INVALID_CONFIG, "Invalid branch name.")
        response = await self._request(
            token, "GET", f"/repos/{repo_full_name}/branches/{quote(branch, safe='/')}"
        )
        sha = response.json().get("commit", {}).get("sha", "")
        if not is_valid_sha(sha):
            raise IntegrationError(IntegrationErrorCode.UNKNOWN, "GitHub returned no commit SHA.")
        return sha

    # ---- plumbing -------------------------------------------------------------------------

    async def _paginate(self, token: str, path: str, params: dict[str, str]) -> list[dict]:
        items: list[dict] = []
        url: str | None = f"{self._base}{path}"
        query: dict[str, str] | None = params
        for _ in range(_MAX_PAGES):
            if url is None:
                break
            response = await self._request(token, "GET", url, params=query)
            items.extend(response.json())
            url = response.links.get("next", {}).get("url")
            query = None  # the next-page URL already carries its query string
        return items

    async def _request(
        self, token: str, method: str, path_or_url: str, params: dict[str, str] | None = None
    ) -> httpx.Response:
        url = path_or_url if path_or_url.startswith("http") else f"{self._base}{path_or_url}"
        try:
            response = await self._http.request(
                method,
                url,
                params=params,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
            )
        except httpx.TimeoutException as exc:
            raise IntegrationError(IntegrationErrorCode.UNKNOWN, "GitHub timed out.") from exc
        except httpx.HTTPError as exc:
            raise IntegrationError(IntegrationErrorCode.UNKNOWN, "Could not reach GitHub.") from exc
        if response.is_success:
            return response
        raise _map_error(response)


def _require_repo(full_name: str) -> None:
    if not is_valid_repo_name(full_name):
        raise IntegrationError(IntegrationErrorCode.INVALID_CONFIG, "Invalid repository name.")


def _map_error(response: httpx.Response) -> IntegrationError:
    status = response.status_code
    remaining = response.headers.get("x-ratelimit-remaining")
    if status == 401:
        return IntegrationError(
            IntegrationErrorCode.AUTH_EXPIRED, "Your GitHub sign-in expired. Please sign in again."
        )
    if status == 429 or (
        status == 403 and (remaining == "0" or "rate limit" in response.text.lower())
    ):
        retry_after = _retry_after(response)
        return IntegrationError(
            IntegrationErrorCode.RATE_LIMITED,
            "GitHub rate limit reached. Try again shortly.",
            retry_after_seconds=retry_after,
        )
    if status in {403, 404}:
        return IntegrationError(
            IntegrationErrorCode.INVALID_CONFIG,
            "GitHub could not find that repository or branch, or you do not have access to it.",
        )
    if status == 422:
        return IntegrationError(IntegrationErrorCode.INVALID_CONFIG, "GitHub rejected the request.")
    return IntegrationError(IntegrationErrorCode.UNKNOWN, f"GitHub returned an error ({status}).")


def _retry_after(response: httpx.Response) -> float | None:
    if (value := response.headers.get("retry-after")) and value.isdigit():
        return float(value)
    if (reset := response.headers.get("x-ratelimit-reset")) and reset.isdigit():
        return max(0.0, float(reset) - time.time())
    return None
