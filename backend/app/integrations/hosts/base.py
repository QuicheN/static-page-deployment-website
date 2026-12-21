"""The interface every hosting provider implements, and the rules for who can host what.

Adapters are deterministic code (never agents). They report failures as `IntegrationError` with
one of the standard codes, and must never put a token in a message or log line.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import BaseModel

from app.analysis.models import AnalysisPlan, Framework


class HostApproval(BaseModel):
    """Payload of the host gate: which connected host the user picked."""

    host: str


class DeployApproval(BaseModel):
    """Payload of the deploy gate: nothing is uploaded until the user sends this."""

    host: str
    site_name: str


@dataclass(frozen=True)
class HostCapabilities:
    static_sites: bool = True
    spa_routing: bool = False  # can send unknown paths to index.html
    custom_headers: bool = False
    max_file_bytes: int | None = None
    max_total_bytes: int | None = None
    max_files: int | None = None


@dataclass(frozen=True)
class HostAccount:
    """Who the token belongs to, for showing "Connected as ..." (never the token itself)."""

    display_name: str


@dataclass(frozen=True)
class SiteInfo:
    site_id: str
    name: str
    url: str  # the public URL of the production site
    published_deploy_id: str | None = None


@dataclass(frozen=True)
class PreviewDeploy:
    """A deployment that is reachable at `preview_url` but not yet the live site."""

    host: str
    site_id: str
    site_name: str
    deploy_id: str
    preview_url: str
    site_existed: bool  # True when the site already had content we may replace on promote
    previous_deploy_id: str | None = None  # what is live now, for rollback


@dataclass(frozen=True)
class LiveDeploy:
    host: str
    site_id: str
    site_name: str
    deploy_id: str
    live_url: str
    previous_deploy_id: str | None = None


class HostAdapter(ABC):
    name: str
    display_name: str

    def __init__(self, token: str, http: httpx.AsyncClient | None = None) -> None:
        self._token = token
        self._http = http or httpx.AsyncClient()

    @classmethod
    @abstractmethod
    def capabilities(cls) -> HostCapabilities: ...

    @classmethod
    @abstractmethod
    def site_name_error(cls, name: str) -> str | None:
        """Why `name` cannot be a site name on this host (plain language), or None if it can."""

    @abstractmethod
    async def validate_token(self) -> HostAccount:
        """Check the token with the host right now. Raises `IntegrationError` if unusable."""

    @abstractmethod
    async def get_site(self, site_name: str) -> SiteInfo | None:
        """The site with this name on this account, or None if there is none."""

    @abstractmethod
    async def deploy_preview(
        self,
        site_name: str,
        build_dir: Path,
        idempotency_key: str,
        *,
        spa_fallback: bool = False,
    ) -> PreviewDeploy:
        """Upload `build_dir` as a preview that is not live. Repeating the call with the same
        `idempotency_key` returns the same deploy instead of uploading again."""

    @abstractmethod
    async def promote(self, preview: PreviewDeploy) -> LiveDeploy:
        """Make a preview the live site. Safe to repeat."""

    @abstractmethod
    async def rollback(self, live: LiveDeploy) -> SiteInfo:
        """Make the deploy that was live before `live` the live one again."""


def needs_spa_fallback(plan: AnalysisPlan) -> bool:
    """Client-rendered apps (Vite, Create React App) need unknown paths sent to index.html."""
    return plan.framework in {Framework.VITE, Framework.CRA}


def check_compatibility(
    capabilities: HostCapabilities, plan: AnalysisPlan | None
) -> tuple[bool, str | None]:
    """Whether a host can serve this site, and if not, why in plain language."""
    if not capabilities.static_sites:
        return False, "This host cannot serve static sites."
    if plan is None:
        return True, None
    if not plan.supported:
        return False, "This project needs a backend, which no supported host can run."
    if needs_spa_fallback(plan) and not capabilities.spa_routing:
        return False, "This app handles its own page routing, which this host does not support."
    return True, None
