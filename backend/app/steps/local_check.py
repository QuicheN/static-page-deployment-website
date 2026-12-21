"""Step 5: serve the build and check it in headless Chromium.

Serves the build output from a temp directory (see `checks/browser.py` for the browser's
lockdown), stores the screenshot and the report, and fails the run with the report when the site
does not pass. The same checker runs against the preview URL in Phase 8.
"""

import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import structlog

from app.checks.browser import CheckerUnavailable, CheckResult, run_check
from app.checks.static_server import serve_directory
from app.orchestrator.registry import Fail, Next, Retry, StepContext, StepResult
from app.storage.artifacts import (
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactStoreError,
    UnsafeArchiveError,
    artifact_key,
)

log = structlog.get_logger()

Checker = Callable[[str], Awaitable[CheckResult]]


@dataclass
class LocalCheckDeps:
    artifacts: ArtifactStore
    checker: Checker = field(default=run_check)  # tests may swap it


class LocalCheckStep:
    name = "local_check"
    max_attempts = 2

    def __init__(self, deps: LocalCheckDeps) -> None:
        self.deps = deps

    async def run(self, ctx: StepContext) -> StepResult:
        build: dict[str, Any] | None = ctx.outputs.get("build")
        output_key = build.get("output_artifact") if build else None
        if not isinstance(output_key, str):
            return Fail("invalid_input", "The build step did not record its output.")

        try:
            with tempfile.TemporaryDirectory() as tmp:
                site = Path(tmp) / "site"
                await self.deps.artifacts.extract_tar_to(output_key, site)
                with serve_directory(site) as base_url:
                    result = await self.deps.checker(base_url + "/")
        except UnsafeArchiveError:
            return Fail("unsafe_source", "The built site contained files that are not allowed.")
        except ArtifactNotFoundError:
            return Fail("invalid_input", "The build output could not be found.")
        except ArtifactStoreError as exc:
            log.warning("local_check_storage_error", error=str(exc))
            return Retry(reason="object store unavailable")
        except CheckerUnavailable as exc:
            log.warning("checker_unavailable", error=str(exc))
            return Retry(reason="Chromium is not available on this worker")

        report = result.report
        artifacts: list[str] = []
        if result.screenshot:
            shot_key = artifact_key(ctx.run.id, self.name, ctx.attempt, "screenshot.png")
            await self.deps.artifacts.put_bytes(shot_key, result.screenshot, "image/png")
            report = report.model_copy(update={"screenshot_key": shot_key})
            artifacts.append(shot_key)
        report_key = artifact_key(ctx.run.id, self.name, ctx.attempt, "report.json")
        await self.deps.artifacts.put_bytes(
            report_key, report.model_dump_json(indent=2).encode(), "application/json"
        )
        artifacts.append(report_key)

        output = {"report": report.model_dump(mode="json"), "report_artifact": report_key}
        if not report.passed:
            first = report.errors[0] if report.errors else "The site did not pass the checks."
            return Fail(
                "local_check_failed",
                f"The built site did not pass the browser check: {first}",
                output=output,
                artifact_keys=artifacts,
            )
        return Next(output=output, artifact_keys=artifacts)
