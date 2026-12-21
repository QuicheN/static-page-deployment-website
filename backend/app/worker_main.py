"""The worker process: claims queued steps and runs them.

    uv run python -m app.worker_main

The API only queues work; this process does it. Run as many copies as you like (jobs are
claimed with `FOR UPDATE SKIP LOCKED`). Ctrl-C or SIGTERM lets the step in progress finish.
"""

import asyncio
import signal

import httpx
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import Settings, get_settings
from app.core.db import get_sessionmaker
from app.core.logging import configure_logging
from app.integrations.github.client import GitHubClient
from app.llm import build_gateway
from app.orchestrator.registry import StepRegistry
from app.orchestrator.worker import Worker
from app.sandbox.base import SandboxProvider
from app.sandbox.factory import get_sandbox_provider
from app.steps.analyze import AnalyzeDeps, AnalyzeStep
from app.steps.apply_fixes import ApplyFixesDeps, ApplyFixesStep
from app.steps.build import BuildDeps, BuildStep
from app.steps.clone import CloneDeps, CloneStep
from app.steps.deploy_preview import DeployPreviewStep
from app.steps.explaining import ExplainingStep
from app.steps.host_common import HostDeps
from app.steps.live_check import LiveCheckStep
from app.steps.local_check import LocalCheckDeps, LocalCheckStep
from app.steps.open_pr import SkipOpenPrStep
from app.steps.promote import PromoteStep
from app.storage.artifacts import ArtifactStore
from app.storage.secrets import LazySecretStore

log = structlog.get_logger()


def build_registry(
    settings: Settings,
    sessionmaker: async_sessionmaker[AsyncSession],
    http: httpx.AsyncClient,
    sandboxes: SandboxProvider | None = None,
) -> StepRegistry:
    """Every pipeline step, wired to its dependencies. New steps are registered here."""
    secrets = LazySecretStore(settings.secret_encryption_key)
    artifacts = ArtifactStore.from_settings(settings)
    sandboxes = sandboxes or get_sandbox_provider(settings)
    hosts = HostDeps(sessionmaker, secrets, artifacts, http)
    gateway = build_gateway(settings)  # no key needed until an agent is actually called

    registry = StepRegistry()
    steps = (
        CloneStep(CloneDeps(sessionmaker, secrets, GitHubClient(http), sandboxes, artifacts)),
        AnalyzeStep(AnalyzeDeps(sessionmaker, artifacts, gateway)),
        ApplyFixesStep(ApplyFixesDeps(artifacts)),
        BuildStep(BuildDeps(sandboxes, artifacts, gateway)),
        LocalCheckStep(LocalCheckDeps(artifacts)),
        DeployPreviewStep(hosts),
        LiveCheckStep(artifacts),
        PromoteStep(hosts),
        SkipOpenPrStep(),
    )
    for step in steps:
        registry.register(ExplainingStep(step, gateway))
    return registry


async def run_worker(
    settings: Settings,
    stop: asyncio.Event,
    sessionmaker: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    sessionmaker = sessionmaker or get_sessionmaker()
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=10.0)) as http:
        registry = build_registry(settings, sessionmaker, http)
        worker = Worker(sessionmaker, registry)
        log.info("worker_started", worker_id=worker.worker_id, sandbox=settings.sandbox_provider)
        await worker.run_forever(stop)
        log.info("worker_stopped", worker_id=worker.worker_id)


async def main() -> None:
    configure_logging()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await run_worker(get_settings(), stop)


if __name__ == "__main__":
    asyncio.run(main())
