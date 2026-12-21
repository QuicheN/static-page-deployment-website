"""Step 8c: make the checked preview the live site."""

import dataclasses

import structlog

from app.integrations.errors import IntegrationError
from app.orchestrator.registry import Fail, Next, StepContext, StepResult
from app.steps.host_common import (
    HostDeps,
    integration_result,
    load_host_token,
    preview_from_output,
    read_deploy_approvals,
)

log = structlog.get_logger()


class PromoteStep:
    name = "promote"
    max_attempts = 3

    def __init__(self, deps: HostDeps) -> None:
        self.deps = deps

    async def run(self, ctx: StepContext) -> StepResult:
        approvals = read_deploy_approvals(ctx)
        if isinstance(approvals, Fail):
            return approvals
        host_choice, _ = approvals

        preview = preview_from_output(ctx.outputs.get("deploy_preview"))
        if preview is None or preview.host != host_choice.host:
            return Fail("invalid_input", "There is no preview to make live.")
        report = (ctx.outputs.get("live_check") or {}).get("report") or {}
        if report.get("passed") is not True:
            # The pipeline never gets here without a pass; this guards against a bug elsewhere.
            return Fail("live_check_required", "The preview has not passed the live check.")

        token = await load_host_token(self.deps, ctx, host_choice.host)
        if isinstance(token, Fail):
            return token
        try:
            live = await self.deps.adapter(host_choice.host, token).promote(preview)
        except IntegrationError as exc:
            log.info("promote_failed", host=host_choice.host, code=exc.code.value)
            return integration_result(exc)

        return Next(output=dataclasses.asdict(live), run_updates={"live_url": live.live_url})
