"""Step 4: apply exactly the fixes the user approved, and nothing else.

The patched source and the combined diff are stored, so the user (and later the pull request)
can see every change we made to their code.
"""

import asyncio
import tempfile
from dataclasses import dataclass
from pathlib import Path

from pydantic import ValidationError

from app.analysis.models import AnalysisPlan, ApprovalError, PlanApproval, check_approval
from app.analysis.patching import PatchError, apply_patch
from app.orchestrator.registry import Fail, Next, Retry, StepContext, StepResult
from app.storage.artifacts import (
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactStoreError,
    artifact_key,
)


@dataclass
class ApplyFixesDeps:
    artifacts: ArtifactStore


class ApplyFixesStep:
    name = "apply_fixes"
    max_attempts = 3

    def __init__(self, deps: ApplyFixesDeps) -> None:
        self.deps = deps

    async def run(self, ctx: StepContext) -> StepResult:
        parsed = self._read_inputs(ctx)
        if isinstance(parsed, Fail):
            return parsed
        plan, approval, source_key = parsed

        approved = [fix for fix in plan.proposed_fixes if fix.id in set(approval.fix_ids)]
        try:
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "source"
                await self.deps.artifacts.extract_tar_to(source_key, root)
                for fix in approved:
                    try:
                        await asyncio.to_thread(apply_patch, fix.patch, root)
                    except PatchError as exc:
                        return Fail(
                            "fix_failed",
                            f"We could not apply the change '{fix.title}': {exc}",
                            output={"fix_id": fix.id},
                        )
                patched_key = artifact_key(
                    ctx.run.id, self.name, ctx.attempt, "source.patched.tar.gz"
                )
                await self.deps.artifacts.put_dir_as_tar(patched_key, root)
            diff_key = artifact_key(ctx.run.id, self.name, ctx.attempt, "fixes.diff")
            diff_text = "".join(fix.patch for fix in approved)
            await self.deps.artifacts.put_bytes(diff_key, diff_text.encode(), "text/x-diff")
        except ArtifactNotFoundError:
            return Fail("unknown", "The cloned source is missing from storage.")
        except ArtifactStoreError as exc:
            return Retry(reason=str(exc))

        return Next(
            output={
                "applied_fix_ids": [fix.id for fix in approved],
                "patched_source": patched_key,
                "diff": diff_key,
                "env_var_names": sorted(approval.env),  # names only; values stay in the approval
            },
            artifact_keys=[patched_key, diff_key],
        )

    @staticmethod
    def _read_inputs(ctx: StepContext) -> tuple[AnalysisPlan, PlanApproval, str] | Fail:
        try:
            plan = AnalysisPlan.model_validate((ctx.outputs.get("analyze") or {}).get("plan"))
            approval = PlanApproval.model_validate(ctx.approvals.get("plan") or {})
            check_approval(plan, approval)
        except (ValidationError, ApprovalError) as exc:
            return Fail("invalid_approval", f"The approval does not match the plan: {exc}")
        source_key = (ctx.outputs.get("clone") or {}).get("source_artifact")
        if not isinstance(source_key, str):
            return Fail("unknown", "The clone step left no source to patch.")
        return plan, approval, source_key
