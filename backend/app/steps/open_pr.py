"""Step 9: hand the changes back as a pull request.

Opening the pull request needs a GitHub App, which arrives in Phase 13. Until then the step
records that it was skipped, so a run still ends in DONE with its live URL.
"""

from app.orchestrator.registry import Next, StepContext, StepResult


class SkipOpenPrStep:
    name = "open_pr"
    max_attempts = 1

    async def run(self, ctx: StepContext) -> StepResult:
        return Next(
            output={
                "skipped": True,
                "reason": "Pull requests are not available yet. Your site is live.",
            }
        )
