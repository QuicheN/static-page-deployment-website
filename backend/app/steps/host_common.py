"""What the deploy_preview, live_check and promote steps share."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import structlog
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import HostConnection
from app.integrations.errors import IntegrationError
from app.integrations.hosts.base import DeployApproval, HostAdapter, HostApproval, PreviewDeploy
from app.integrations.hosts.registry import HOSTS, make_adapter
from app.orchestrator.registry import Fail, Retry, StepContext
from app.storage.artifacts import ArtifactStore
from app.storage.secrets import SecretStore

log = structlog.get_logger()

AdapterFactory = Callable[[str, str], HostAdapter]  # (host name, token) -> adapter


@dataclass
class HostDeps:
    sessionmaker: async_sessionmaker[AsyncSession]
    secrets: SecretStore
    artifacts: ArtifactStore
    http: httpx.AsyncClient | None = None
    adapter_factory: AdapterFactory | None = field(default=None)  # tests may replace it

    def adapter(self, host: str, token: str) -> HostAdapter:
        if self.adapter_factory is not None:
            return self.adapter_factory(host, token)
        return make_adapter(host, token, self.http)


def integration_result(exc: IntegrationError) -> Fail | Retry:
    """Retry what may pass by itself; fail, with the reason, what will not."""
    if exc.retryable:
        return Retry(after_seconds=exc.retry_after_seconds, reason=str(exc))
    return Fail(exc.code.value, str(exc))


def read_deploy_approvals(ctx: StepContext) -> tuple[HostApproval, DeployApproval] | Fail:
    """The host and deploy approvals, re-checked here: a step never trusts that the API did."""
    try:
        host = HostApproval.model_validate(ctx.approvals.get("host"))
        deploy = DeployApproval.model_validate(ctx.approvals.get("deploy"))
    except ValidationError:
        return Fail("invalid_approval", "The host or deploy approval is missing or malformed.")
    if host.host != deploy.host or host.host not in HOSTS:
        return Fail("invalid_approval", "The deploy approval does not match the chosen host.")
    return host, deploy


async def load_host_token(deps: HostDeps, ctx: StepContext, host: str) -> str | Fail:
    async with deps.sessionmaker() as session:
        encrypted = await session.scalar(
            select(HostConnection.encrypted_token).where(
                HostConnection.user_id == ctx.run.user_id, HostConnection.host == host
            )
        )
    if encrypted is None:
        return Fail(
            "auth_expired",
            f"Your {HOSTS[host].display_name} account is not connected. Connect it and try again.",
        )
    return deps.secrets.decrypt(encrypted)


def preview_from_output(output: dict[str, Any] | None) -> PreviewDeploy | None:
    try:
        return PreviewDeploy(**(output or {}))
    except TypeError:
        return None
