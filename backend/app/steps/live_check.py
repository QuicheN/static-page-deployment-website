"""Step 8b: run the same browser check on the host's preview URL, before anything goes live.

If it fails, the run stops here with the report. The preview was never promoted, so whatever was
live before is still live.
"""

from urllib.parse import urlsplit

from app.checks.browser import CheckerUnavailable, run_check
from app.orchestrator.registry import Fail, Next, Retry, StepContext, StepResult
from app.steps.local_check import Checker, store_report
from app.storage.artifacts import ArtifactStore


class LiveCheckStep:
    name = "live_check"
    max_attempts = 2

    def __init__(
        self, artifacts: ArtifactStore, checker: Checker = run_check, allow_http: bool = False
    ) -> None:
        self.artifacts = artifacts
        self.checker = checker
        self.allow_http = allow_http  # tests serve previews from 127.0.0.1

    async def run(self, ctx: StepContext) -> StepResult:
        url = (ctx.outputs.get("deploy_preview") or {}).get("preview_url")
        allowed = {"https", "http"} if self.allow_http else {"https"}
        if not isinstance(url, str) or urlsplit(url).scheme not in allowed:
            return Fail("invalid_input", "There is no secure preview address to check.")
        try:
            result = await self.checker(url)
        except CheckerUnavailable:
            return Retry(reason="Chromium is not available on this worker")

        report, output, artifacts = await store_report(self.artifacts, ctx, self.name, result)
        if not report.passed:
            first = report.errors[0] if report.errors else "The site did not pass the checks."
            return Fail(
                "live_check_failed",
                "The preview did not pass the browser check, so it was not made live. "
                f"Your live site was not changed. {first}",
                output=output,
                artifact_keys=artifacts,
            )
        return Next(output=output, artifact_keys=artifacts)
