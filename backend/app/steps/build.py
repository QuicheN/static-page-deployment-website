"""Step 5: build the site in a sandbox.

Install runs with network access limited to package registries and WITHOUT the user's env vars
(install scripts are untrusted code). The network is then cut and only afterwards does the build
run, with the approved public env vars. The commands come from a fixed allowlist, never from
strings found in the repository. Plain HTML runs no code at all, so it needs no sandbox.
"""

import asyncio
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any

import structlog
from pydantic import ValidationError

from app.agents.build_fixer import BuildFix, FixAttempt, NoFix, propose_fix, vet_patch
from app.analysis.commands import is_allowed_build, is_allowed_install
from app.analysis.models import (
    AnalysisPlan,
    ApprovalError,
    Framework,
    PlanApproval,
    check_approval,
)
from app.analysis.patching import PatchError, apply_patch
from app.core.redaction import redact
from app.integrations.errors import IntegrationError
from app.llm import LlmError, LlmGateway, UsageMeter
from app.llm.results import llm_error_result
from app.orchestrator.registry import Fail, Next, Retry, StepContext, StepResult
from app.sandbox.base import (
    ExecResult,
    NetworkPolicy,
    Sandbox,
    SandboxError,
    SandboxLimits,
    SandboxProvider,
)
from app.storage.artifacts import (
    ArtifactNotFoundError,
    ArtifactStore,
    ArtifactStoreError,
    UnsafeArchiveError,
    artifact_key,
)

log = structlog.get_logger()

SRC_DIR = "/workspace/src"
LOG_TAIL_BYTES = 64 * 1024
FAIL_TAIL_CHARS = 4000  # how much of the log goes into the step output (the rest is the artifact)
MAX_OUTPUT_MB = 500
MAX_FIX_ATTEMPTS = 3  # build fixer tries per run before we give up and show its diagnosis

_PLAIN_SKIP_TOP_LEVEL = {"node_modules"}  # dotfiles and dot-directories are skipped too


@dataclass
class BuildDeps:
    sandboxes: SandboxProvider
    artifacts: ArtifactStore
    gateway: LlmGateway | None = None  # None: a failed build just fails (no build fixer)


@dataclass
class _FixState:
    """What the build fixer has done so far in this step execution."""

    meter: UsageMeter
    attempts: list[FixAttempt] = field(default_factory=list)
    applied: list[BuildFix] = field(default_factory=list)
    diagnosis: str = ""
    error_code: str | None = None
    gave_up: bool = False


class BuildStep:
    name = "build"
    max_attempts = 2

    def __init__(
        self,
        deps: BuildDeps,
        install_timeout: float = 600,
        build_timeout: float = 600,
    ) -> None:
        self.deps = deps
        self.install_timeout = install_timeout
        self.build_timeout = build_timeout

    async def run(self, ctx: StepContext) -> StepResult:
        inputs = self._read_inputs(ctx)
        if isinstance(inputs, Fail):
            return inputs
        plan, approval, source_key = inputs
        try:
            if plan.framework == Framework.PLAIN_HTML:
                return await self._plain_html(ctx, source_key)
            return await self._node_build(ctx, plan, approval, source_key)
        except ArtifactNotFoundError:
            return Fail("unknown", "The patched source is missing from storage.")
        except UnsafeArchiveError as exc:
            return Fail("unsafe_source", f"The source archive was refused: {exc}")
        except (ArtifactStoreError, SandboxError) as exc:
            return Retry(reason=f"{type(exc).__name__}: {exc}")

    # ---- plain HTML: copy, no code runs ---------------------------------------------------

    async def _plain_html(self, ctx: StepContext, source_key: str) -> StepResult:
        with tempfile.TemporaryDirectory() as tmp:
            source, output = Path(tmp) / "source", Path(tmp) / "output"
            await self.deps.artifacts.extract_tar_to(source_key, source)
            count = await asyncio.to_thread(_copy_public_files, source, output)
            has_index = (output / "index.html").is_file()
            out_key = artifact_key(ctx.run.id, self.name, ctx.attempt, "output.tar.gz")
            await self.deps.artifacts.put_dir_as_tar(out_key, output)
        return Next(
            output={
                "output_artifact": out_key,
                "output_dir": ".",
                "file_count": count,
                "has_index_html": has_index,
                "sandboxed": False,
            },
            artifact_keys=[out_key],
        )

    # ---- Node projects: install, cut the network, build ------------------------------------

    async def _node_build(
        self, ctx: StepContext, plan: AnalysisPlan, approval: PlanApproval, source_key: str
    ) -> StepResult:
        if not (plan.install_command and plan.build_command and plan.output_dir):
            return Fail("invalid_plan", "The plan is missing a command or an output folder.")
        log_key = artifact_key(ctx.run.id, self.name, ctx.attempt, "build.log")
        sections: list[str] = []
        fixes = _FixState(meter=UsageMeter(ctx.llm_tokens_used))
        sandbox = await self.deps.sandboxes.create(SandboxLimits(wall_clock_seconds=1500))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "src"
                await self.deps.artifacts.extract_tar_to(source_key, source)
                await sandbox.upload(source, SRC_DIR)

                await sandbox.set_network(NetworkPolicy.PACKAGE_REGISTRIES)
                install = await sandbox.exec(
                    plan.install_command,
                    timeout=self.install_timeout,
                    env={"CI": "true"},
                    cwd=SRC_DIR,
                )
                sections.append(_section(plan.install_command, install))
                if not install.ok:
                    return await self._fail("install", install, sections, log_key)

                await sandbox.set_network(NetworkPolicy.NONE)  # the build must not reach out
                env = {"CI": "true", **approval.env}
                build = await sandbox.exec(
                    plan.build_command, timeout=self.build_timeout, env=env, cwd=SRC_DIR
                )
                sections.append(_section(plan.build_command, build))
                while not build.ok and self._may_try_to_fix(build, fixes):
                    build = await self._try_fix(
                        plan.build_command, build, env, source, sandbox, sections, fixes
                    )
                if not build.ok:
                    return self._with_fixes(
                        await self._fail("build", build, sections, log_key), fixes
                    )

            result = await self._collect_output(ctx, plan, sandbox, sections, log_key)
            if isinstance(result, Next) and fixes.applied:
                result = await self._record_fixes(ctx, result, fixes)
            return self._with_fixes(result, fixes)
        finally:
            await sandbox.destroy()

    # ---- the build fixer: a few small, vetted patches, each followed by a fresh build ---------

    def _may_try_to_fix(self, build: ExecResult, fixes: "_FixState") -> bool:
        return (
            self.deps.gateway is not None
            and not build.timed_out
            and not fixes.gave_up
            and len(fixes.attempts) < MAX_FIX_ATTEMPTS
        )

    async def _try_fix(
        self,
        command: str,
        failed: ExecResult,
        env: dict[str, str],
        source: Path,
        sandbox: Sandbox,
        sections: list[str],
        fixes: "_FixState",
    ) -> ExecResult:
        """Ask the fixer about the failure, apply its patch, and build again. Returns the result
        of the build to continue with (the same `failed` result if there was nothing to apply)."""
        assert self.deps.gateway is not None
        tail = redact(_section(command, failed))[-FAIL_TAIL_CHARS:]
        try:
            proposal = await propose_fix(
                self.deps.gateway, fixes.meter, source, command, tail, fixes.attempts
            )
        except (LlmError, IntegrationError) as exc:
            fixes.gave_up = (
                True  # a refusal, a busy service or a spent budget: the build just fails
            )
            outcome = llm_error_result(exc, fixes.meter)
            fixes.error_code = outcome.error_code if isinstance(outcome, Fail) else "model_busy"
            log.warning("build_fixer_unavailable", error=type(exc).__name__)
            return failed
        if isinstance(proposal, NoFix):
            fixes.gave_up = True
            fixes.diagnosis = proposal.diagnosis or fixes.diagnosis
            fixes.attempts.append(
                FixAttempt(proposal.diagnosis, "", f"not applied: {proposal.reason}")
            )
            return failed

        fixes.diagnosis = proposal.diagnosis
        try:
            vet_patch(proposal.patch)
            changed = await asyncio.to_thread(
                partial(apply_patch, proposal.patch, source, lenient=True)
            )
        except (PatchError, ValueError) as exc:
            fixes.attempts.append(
                FixAttempt(proposal.diagnosis, proposal.patch, f"not applied: {exc}")
            )
            return failed
        for path in changed:
            await sandbox.upload(source / path, f"{SRC_DIR}/{path}")
        rebuilt = await sandbox.exec(command, timeout=self.build_timeout, env=env, cwd=SRC_DIR)
        sections.append(_section(f"{command}  # after fix: {proposal.title}", rebuilt))
        fixes.applied.append(proposal)
        if rebuilt.ok:
            result_note = "the build now succeeds"
        else:
            result_note = (
                "the build still failed, ending with:\n"
                + redact(_section(command, rebuilt))[-1500:]
            )
        fixes.attempts.append(FixAttempt(proposal.diagnosis, proposal.patch, result_note))
        return rebuilt

    async def _record_fixes(self, ctx: StepContext, result: Next, fixes: "_FixState") -> Next:
        """Store the combined diff of what the fixer changed, for the approval screen and the PR."""
        key = artifact_key(ctx.run.id, self.name, ctx.attempt, "build_fixes.diff")
        diff = "".join(fix.patch for fix in fixes.applied)
        await self.deps.artifacts.put_bytes(key, diff.encode(), "text/x-diff")
        return replace(
            result,
            artifact_keys=[*(result.artifact_keys or []), key],
            output={**(result.output or {}), "build_fixes_diff": key},
        )

    @staticmethod
    def _with_fixes(result: StepResult, fixes: "_FixState") -> StepResult:
        """Add what the build fixer did (and used) to a finished step result."""
        if not isinstance(result, Next | Fail):
            return result
        extra: dict[str, Any] = {}
        if fixes.applied:
            extra["build_fixes"] = [
                {
                    "id": f"build-fix-{n}",
                    "title": fix.title,
                    "description": fix.description,
                    "diagnosis": fix.diagnosis,
                    "patch": fix.patch,
                }
                for n, fix in enumerate(fixes.applied, 1)
            ]
        if fixes.attempts:
            extra["fix_attempts"] = len(fixes.attempts)
            extra["fix_log"] = [  # what each try concluded and what became of it, trimmed
                {"diagnosis": a.diagnosis[:300], "outcome": a.outcome[:300]} for a in fixes.attempts
            ]
        if fixes.error_code:
            extra["fixer_error"] = fixes.error_code
        usage = fixes.meter.snapshot()
        if isinstance(result, Fail) and fixes.diagnosis:
            extra["diagnosis"] = fixes.diagnosis
            result = replace(result, message=f"{result.message} Our best guess: {fixes.diagnosis}")
        return replace(result, output={**(result.output or {}), **extra}, usage=usage)

    async def _collect_output(
        self,
        ctx: StepContext,
        plan: AnalysisPlan,
        sandbox: Sandbox,
        sections: list[str],
        log_key: str,
    ) -> StepResult:
        out_path = f"{SRC_DIR}/{plan.output_dir}"
        listing = await sandbox.exec(f"find '{out_path}' -type f | wc -l")
        count = int(listing.stdout.strip() or 0) if listing.ok else 0
        if count == 0:
            await self._store_log(log_key, sections)
            return Fail(
                "output_missing",
                f"The build finished, but it did not produce any files in '{plan.output_dir}'.",
                output={"stage": "output", "output_dir": plan.output_dir},
                artifact_keys=[log_key],
            )
        size = await sandbox.exec(f"du -sm '{out_path}'")
        if size.ok and int(size.stdout.split()[0] or 0) > MAX_OUTPUT_MB:
            await self._store_log(log_key, sections)
            return Fail(
                "output_too_large",
                f"The built site is larger than {MAX_OUTPUT_MB} MB.",
                artifact_keys=[log_key],
            )

        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            await sandbox.download_dir(out_path, output)
            has_index = (output / "index.html").is_file()
            out_key = artifact_key(ctx.run.id, self.name, ctx.attempt, "output.tar.gz")
            await self.deps.artifacts.put_dir_as_tar(out_key, output)
        await self._store_log(log_key, sections)
        return Next(
            output={
                "output_artifact": out_key,
                "log_artifact": log_key,
                "output_dir": plan.output_dir,
                "file_count": count,
                "has_index_html": has_index,
                "sandboxed": True,
            },
            artifact_keys=[out_key, log_key],
        )

    async def _fail(
        self, stage: str, result: ExecResult, sections: list[str], log_key: str
    ) -> Fail:
        await self._store_log(log_key, sections)
        if result.timed_out:
            message = f"The {stage} took too long and was stopped."
        else:
            message = f"The {stage} failed (exit code {result.exit_code})."
        tail = redact(("\n".join(sections))[-FAIL_TAIL_CHARS:])
        return Fail(
            "build_failed",
            message,
            output={
                "stage": stage,
                "exit_code": result.exit_code,
                "timed_out": result.timed_out,
                "log_tail": tail,
            },
            artifact_keys=[log_key],
        )

    async def _store_log(self, key: str, sections: list[str]) -> None:
        text = redact("\n".join(sections))
        data = text.encode(errors="replace")[-LOG_TAIL_BYTES * 2 :]
        await self.deps.artifacts.put_bytes(key, data, "text/plain")

    # ---- validating what we were handed ----------------------------------------------------

    @staticmethod
    def _read_inputs(ctx: StepContext) -> tuple[AnalysisPlan, PlanApproval, str] | Fail:
        try:
            plan = AnalysisPlan.model_validate((ctx.outputs.get("analyze") or {}).get("plan"))
            approval = PlanApproval.model_validate(ctx.approvals.get("plan") or {})
            check_approval(plan, approval)
        except (ValidationError, ApprovalError) as exc:
            return Fail("invalid_approval", f"The approval does not match the plan: {exc}")
        source_key = (ctx.outputs.get("apply_fixes") or {}).get("patched_source")
        if not isinstance(source_key, str):
            return Fail("unknown", "There is no patched source to build.")
        if plan.framework != Framework.PLAIN_HTML:
            if not is_allowed_install(plan.install_command):
                return Fail("invalid_plan", "The install command in the plan is not allowed.")
            if not is_allowed_build(plan.build_command):
                return Fail("invalid_plan", "The build command in the plan is not allowed.")
            if not plan.output_dir or plan.output_dir == ".":
                return Fail("invalid_plan", "The plan has no output folder.")
        return plan, approval, source_key


def _section(command: str, result: ExecResult) -> str:
    status = "timed out" if result.timed_out else f"exit code {result.exit_code}"
    return (
        f"$ {command}\n[{status}]\n--- stdout ---\n{result.stdout}\n"
        f"--- stderr ---\n{result.stderr}\n"
    )


def _copy_public_files(source: Path, output: Path) -> int:
    """Copy a plain-HTML project for publishing, leaving out dotfiles (like .env and .git),
    dot-directories and node_modules. Symlinks are skipped."""
    count = 0
    output.mkdir(parents=True)
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        parts = relative.parts
        if any(p.startswith(".") for p in parts) and parts[0] != ".well-known":
            continue
        if parts[0] in _PLAIN_SKIP_TOP_LEVEL or path.is_symlink():
            continue
        target = output / relative
        if path.is_dir():
            target.mkdir(parents=True, exist_ok=True)
        elif path.is_file():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            count += 1
    return count
