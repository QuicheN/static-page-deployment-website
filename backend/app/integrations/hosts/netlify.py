"""Netlify adapter, written against https://open-api.netlify.com (spec v3.2.0, read 2026-12-21).

Uploads use Netlify's file-digest deploy: send the SHA-1 of every file, then upload only the
files Netlify says it is missing. A deploy created with `draft: true` is a preview: it has its
own URL and never becomes the live site until it is restored (published).

Netlify has no idempotency key. We put ours in the deploy's `title` and look for it before
creating a new deploy, so repeating the same deploy step finds the deploy it already made.

Confirmed against the real Netlify on 2026-12-21 (`tests/test_netlify_live.py`): a draft deploy
can be published with `restore`, and `restore` also rolls back; `title` comes back on the deploy;
a draft's preview URL is only reachable anonymously when the account's site protection allows it;
the deploy list hides drafts when `deploy-previews=true` is sent, so we do not send it.

Still unconfirmed: the exact status for a taken site name (we map 422 to INVALID_CONFIG), and
whether `_redirects` in a digest deploy is honored for single-page apps.
"""

import asyncio
import hashlib
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.integrations.hosts.base import (
    HostAccount,
    HostAdapter,
    HostCapabilities,
    LiveDeploy,
    PreviewDeploy,
    SiteInfo,
)

log = structlog.get_logger()

API_BASE = "https://api.netlify.com/api/v1"
SITE_NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
SPA_REDIRECTS = b"/*    /index.html   200\n"
UPLOAD_CONCURRENCY = 5
UPLOAD_ATTEMPTS = 3
DEPLOY_READY_TIMEOUT_SECONDS = 300.0
LIST_DEPLOYS_PER_PAGE = 100
TIMEOUT = httpx.Timeout(60.0, connect=10.0)


SITE_NAME_RULE = (
    "Site names use lowercase letters, numbers and hyphens (up to 63 characters), and cannot "
    "start or end with a hyphen."
)


def is_valid_site_name(name: str) -> bool:
    return bool(SITE_NAME.match(name))


@dataclass(frozen=True)
class _File:
    path: str  # "/index.html"
    sha1: str
    source: Path | bytes


def _collect_files(build_dir: Path, spa_fallback: bool) -> list[_File]:
    files: list[_File] = []
    for path in sorted(build_dir.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue  # never follow links out of the build directory
        files.append(_File("/" + path.relative_to(build_dir).as_posix(), _sha1_file(path), path))
    if spa_fallback and not any(f.path == "/_redirects" for f in files):
        files.append(_File("/_redirects", hashlib.sha1(SPA_REDIRECTS).hexdigest(), SPA_REDIRECTS))
    return files


def _sha1_file(path: Path) -> str:
    digest = hashlib.sha1()  # noqa: S324 - Netlify's deploy API identifies files by SHA-1
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _read(source: Path | bytes) -> bytes:
    return source if isinstance(source, bytes) else source.read_bytes()


class NetlifyAdapter(HostAdapter):
    name = "netlify"
    display_name = "Netlify"

    def __init__(
        self,
        token: str,
        http: httpx.AsyncClient | None = None,
        *,
        api_base: str = API_BASE,
        poll_interval: float = 2.0,
        ready_timeout: float = DEPLOY_READY_TIMEOUT_SECONDS,
    ) -> None:
        super().__init__(token, http or httpx.AsyncClient(timeout=TIMEOUT))
        self._base = api_base.rstrip("/")
        self._poll_interval = poll_interval
        self._ready_timeout = ready_timeout

    @classmethod
    def capabilities(cls) -> HostCapabilities:
        # Netlify publishes no size limits for file-digest deploys that we could confirm, so none
        # are claimed here.
        return HostCapabilities(static_sites=True, spa_routing=True, custom_headers=True)

    @classmethod
    def site_name_error(cls, name: str) -> str | None:
        return None if is_valid_site_name(name) else SITE_NAME_RULE

    # ---- account and sites ----------------------------------------------------------------

    async def validate_token(self) -> HostAccount:
        user = (await self._request("GET", "/user")).json()
        return HostAccount(
            display_name=str(user.get("full_name") or user.get("email") or "Netlify")
        )

    async def get_site(self, site_name: str) -> SiteInfo | None:
        _require_site_name(site_name)
        # Netlify accepts a site's id or its domain wherever a site id is expected.
        response = await self._request(
            "GET", f"/sites/{site_name}.netlify.app", allow_not_found=True
        )
        return None if response.status_code == 404 else _site_info(response.json())

    async def _create_site(self, site_name: str) -> SiteInfo:
        response = await self._request("POST", "/sites", json={"name": site_name})
        return _site_info(response.json())

    # ---- deploys --------------------------------------------------------------------------

    async def deploy_preview(
        self,
        site_name: str,
        build_dir: Path,
        idempotency_key: str,
        *,
        spa_fallback: bool = False,
    ) -> PreviewDeploy:
        _require_site_name(site_name)
        site = await self.get_site(site_name)
        existed = site is not None
        if site is None:
            site = await self._create_site(site_name)
        title = f"deploy-assistant {idempotency_key}"

        deploy = await self._find_ready_deploy(site.site_id, title)
        if deploy is None:
            files = await asyncio.to_thread(_collect_files, build_dir, spa_fallback)
            if not any(f.path == "/index.html" for f in files):
                raise IntegrationError(
                    IntegrationErrorCode.INVALID_CONFIG, "The build has no index.html to deploy."
                )
            created = await self._request(
                "POST",
                f"/sites/{site.site_id}/deploys",
                params={"title": title},
                json={"files": {f.path: f.sha1 for f in files}, "draft": True},
            )
            created_body = created.json()
            deploy_id = str(created_body["id"])
            await self._upload_required(deploy_id, files, set(created_body.get("required") or []))
            deploy = await self._wait_until_ready(deploy_id)

        return PreviewDeploy(
            host=self.name,
            site_id=site.site_id,
            site_name=site_name,
            deploy_id=str(deploy["id"]),
            preview_url=_preview_url(deploy, site_name),
            site_existed=existed,
            previous_deploy_id=site.published_deploy_id,
        )

    async def promote(self, preview: PreviewDeploy) -> LiveDeploy:
        site = await self._get_site_by_id(preview.site_id)
        if site.published_deploy_id != preview.deploy_id:  # repeating a promote is a no-op
            await self._request(
                "POST", f"/sites/{preview.site_id}/deploys/{preview.deploy_id}/restore"
            )
            site = await self._get_site_by_id(preview.site_id)
        return LiveDeploy(
            host=self.name,
            site_id=preview.site_id,
            site_name=preview.site_name,
            deploy_id=preview.deploy_id,
            live_url=site.url,
            previous_deploy_id=preview.previous_deploy_id,
        )

    async def rollback(self, live: LiveDeploy) -> SiteInfo:
        if not live.previous_deploy_id:
            raise IntegrationError(
                IntegrationErrorCode.INVALID_CONFIG,
                "This site had no earlier version to go back to.",
            )
        site = await self._get_site_by_id(live.site_id)
        if site.published_deploy_id != live.previous_deploy_id:
            await self._request(
                "POST", f"/sites/{live.site_id}/deploys/{live.previous_deploy_id}/restore"
            )
            site = await self._get_site_by_id(live.site_id)
        return site

    # ---- helpers --------------------------------------------------------------------------

    async def _get_site_by_id(self, site_id: str) -> SiteInfo:
        return _site_info((await self._request("GET", f"/sites/{site_id}")).json())

    async def _find_ready_deploy(self, site_id: str, title: str) -> dict[str, Any] | None:
        response = await self._request(
            "GET",
            f"/sites/{site_id}/deploys",
            # No `deploy-previews` filter: on the real Netlify it hides draft deploys, which is
            # what we create, so the lookup found nothing and a retry deployed twice.
            params={"per_page": str(LIST_DEPLOYS_PER_PAGE)},
        )
        for deploy in response.json():
            if deploy.get("title") == title and deploy.get("state") == "ready":
                return deploy
        return None

    async def _upload_required(
        self, deploy_id: str, files: list[_File], required: set[str]
    ) -> None:
        todo = [f for f in files if f.sha1 in required]
        gate = asyncio.Semaphore(UPLOAD_CONCURRENCY)

        async def upload(f: _File) -> None:
            data = await asyncio.to_thread(_read, f.source)
            async with gate:
                for attempt in range(1, UPLOAD_ATTEMPTS + 1):
                    try:
                        await self._request(
                            "PUT",
                            f"/deploys/{deploy_id}/files/{quote(f.path.lstrip('/'), safe='/')}",
                            content=data,
                            headers={"Content-Type": "application/octet-stream"},
                        )
                        return
                    except IntegrationError as exc:
                        # Netlify says retrying a timed-out upload is safe.
                        if not exc.retryable or attempt == UPLOAD_ATTEMPTS:
                            raise
                        await asyncio.sleep(min(2.0**attempt * 0.1, 2.0))

        await asyncio.gather(*(upload(f) for f in todo))

    async def _wait_until_ready(self, deploy_id: str) -> dict[str, Any]:
        deadline = time.monotonic() + self._ready_timeout
        while True:
            deploy = (await self._request("GET", f"/deploys/{deploy_id}")).json()
            state = deploy.get("state")
            if state == "ready":
                return deploy
            if state == "error":
                reason = str(deploy.get("error_message") or "no reason given")[:200]
                raise IntegrationError(
                    IntegrationErrorCode.INVALID_CONFIG,
                    f"Netlify could not publish the files: {reason}",
                )
            if time.monotonic() >= deadline:
                raise IntegrationError(
                    IntegrationErrorCode.UNKNOWN, "Netlify took too long to prepare the deploy."
                )
            await asyncio.sleep(self._poll_interval)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        allow_not_found: bool = False,
        **kwargs: Any,
    ) -> httpx.Response:
        headers: dict[str, str] = {
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "static-site-deploy-assistant",
        }
        headers.update(kwargs.pop("headers", None) or {})
        try:
            response = await self._http.request(
                method, f"{self._base}{path}", headers=headers, **kwargs
            )
        except httpx.TimeoutException as exc:
            raise IntegrationError(IntegrationErrorCode.UNKNOWN, "Netlify timed out.") from exc
        except httpx.HTTPError as exc:
            raise IntegrationError(
                IntegrationErrorCode.UNKNOWN, "Could not reach Netlify."
            ) from exc
        if response.is_success or (allow_not_found and response.status_code == 404):
            return response
        raise _map_error(response)


def _require_site_name(name: str) -> None:
    if not is_valid_site_name(name):
        raise IntegrationError(IntegrationErrorCode.INVALID_CONFIG, SITE_NAME_RULE)


def _site_info(body: Mapping[str, Any]) -> SiteInfo:
    published = body.get("published_deploy") or {}
    name = str(body.get("name") or "")
    return SiteInfo(
        site_id=str(body["id"]),
        name=name,
        url=str(body.get("ssl_url") or body.get("url") or f"https://{name}.netlify.app"),
        published_deploy_id=str(published["id"]) if published.get("id") else None,
    )


def _preview_url(deploy: Mapping[str, Any], site_name: str) -> str:
    return str(
        deploy.get("deploy_ssl_url")
        or deploy.get("deploy_url")
        or f"https://{deploy['id']}--{site_name}.netlify.app"
    )


def _map_error(response: httpx.Response) -> IntegrationError:
    status = response.status_code
    if status == 401:
        return IntegrationError(
            IntegrationErrorCode.AUTH_EXPIRED,
            "Netlify did not accept the access token. Create a new one and connect again.",
        )
    if status == 429:
        return IntegrationError(
            IntegrationErrorCode.RATE_LIMITED,
            "Netlify rate limit reached. Try again shortly.",
            retry_after_seconds=_retry_after(response),
        )
    if status == 402:
        return IntegrationError(
            IntegrationErrorCode.QUOTA_EXCEEDED, "Your Netlify plan's limit has been reached."
        )
    if status == 403:
        return IntegrationError(
            IntegrationErrorCode.INVALID_CONFIG,
            "Netlify says this token is not allowed to do that on this account.",
        )
    if status == 404:
        return IntegrationError(IntegrationErrorCode.INVALID_CONFIG, "Netlify could not find that.")
    if status == 422:
        return IntegrationError(
            IntegrationErrorCode.INVALID_CONFIG,
            "Netlify refused the request. The site name may already be taken.",
        )
    return IntegrationError(IntegrationErrorCode.UNKNOWN, f"Netlify returned an error ({status}).")


def _retry_after(response: httpx.Response) -> float | None:
    if (value := response.headers.get("retry-after")) and value.isdigit():
        return float(value)
    if (reset := response.headers.get("x-ratelimit-reset")) and reset.isdigit():
        return max(1.0, float(reset) - time.time())
    return None
