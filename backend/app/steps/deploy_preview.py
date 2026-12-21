"""Step 7: upload the build to the user's host as a preview that is not live.

Runs only after the user approved the host and the site name (the deploy gate). Repeating the
step with the same idempotency key finds the deploy it already made instead of making another.
"""

import dataclasses
import tempfile
from pathlib import Path

import structlog
from pydantic import ValidationError

from app.analysis.models import AnalysisPlan
from app.integrations.errors import IntegrationError
from app.integrations.hosts.base import HostCapabilities, needs_spa_fallback
from app.integrations.hosts.registry import HOSTS
from app.orchestrator.registry import Fail, Next, Retry, StepContext, StepResult
from app.steps.host_common import (
    HostDeps,
    integration_result,
    load_host_token,
    read_deploy_approvals,
)
from app.storage.artifacts import (
    ArtifactNotFoundError,
    ArtifactStoreError,
    UnsafeArchiveError,
)

log = structlog.get_logger()


def _limit_problem(caps: HostCapabilities, directory: Path) -> str | None:
    files = [p for p in directory.rglob("*") if p.is_file() and not p.is_symlink()]
    if caps.max_files is not None and len(files) > caps.max_files:
        return f"The site has {len(files)} files, more than this host accepts ({caps.max_files})."
    sizes = [p.stat().st_size for p in files]
    if caps.max_file_bytes is not None and sizes and max(sizes) > caps.max_file_bytes:
        return "A file in the site is larger than this host accepts."
    if caps.max_total_bytes is not None and sum(sizes) > caps.max_total_bytes:
        return "The site is larger in total than this host accepts."
    return None


class DeployPreviewStep:
    name = "deploy_preview"
    max_attempts = 3

    def __init__(self, deps: HostDeps) -> None:
        self.deps = deps

    async def run(self, ctx: StepContext) -> StepResult:
        approvals = read_deploy_approvals(ctx)
        if isinstance(approvals, Fail):
            return approvals
        host_choice, deploy = approvals

        build = ctx.outputs.get("build") or {}
        output_key = build.get("output_artifact")
        try:
            plan = AnalysisPlan.model_validate((ctx.outputs.get("analyze") or {}).get("plan"))
        except ValidationError:
            return Fail("invalid_input", "The analysis result is missing.")
        if not isinstance(output_key, str):
            return Fail("invalid_input", "The build step did not record its output.")

        token = await load_host_token(self.deps, ctx, host_choice.host)
        if isinstance(token, Fail):
            return token
        adapter = self.deps.adapter(host_choice.host, token)
        caps = HOSTS[host_choice.host].capabilities()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                site = Path(tmp) / "site"
                await self.deps.artifacts.extract_tar_to(output_key, site)
                if (problem := _limit_problem(caps, site)) is not None:
                    return Fail("host_limits", problem)
                preview = await adapter.deploy_preview(
                    deploy.site_name,
                    site,
                    ctx.idempotency_key,
                    spa_fallback=needs_spa_fallback(plan) and caps.spa_routing,
                )
        except UnsafeArchiveError:
            return Fail("unsafe_source", "The built site contained files that are not allowed.")
        except ArtifactNotFoundError:
            return Fail("invalid_input", "The build output could not be found.")
        except ArtifactStoreError as exc:
            log.warning("deploy_preview_storage_error", error=str(exc))
            return Retry(reason="object store unavailable")
        except IntegrationError as exc:
            log.info("deploy_preview_failed", host=host_choice.host, code=exc.code.value)
            return integration_result(exc)

        return Next(
            output=dataclasses.asdict(preview),
            run_updates={"host": host_choice.host, "site_name": deploy.site_name},
        )
