"""Step 5: build the site in a sandbox.

Install runs with network access limited to package registries and WITHOUT the user's env vars
(install scripts are untrusted code). The network is then cut and only afterwards does the build
run, with the approved public env vars. The commands come from a fixed allowlist, never from
strings found in the repository. Plain HTML runs no code at all, so it needs no sandbox.
"""

import asyncio
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import structlog
from pydantic import ValidationError

from app.analysis.models import (
    AnalysisPlan,
    ApprovalError,
    Framework,
    PlanApproval,
    check_approval,
)
from app.core.redaction import redact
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

_INSTALL_COMMANDS = re.compile(
    r"^(npm ci|npm install"
    r"|pnpm install( --frozen-lockfile)?"
    r"|yarn install( --frozen-lockfile| --immutable)?)$"
)
_BUILD_COMMANDS = re.compile(r"^(npm|pnpm|yarn) run build$")
_PLAIN_SKIP_TOP_LEVEL = {"node_modules"}  # dotfiles and dot-directories are skipped too


@dataclass
class BuildDeps:
    sandboxes: SandboxProvider
    artifacts: ArtifactStore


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
        sandbox = await self.deps.sandboxes.create(SandboxLimits(wall_clock_seconds=1500))
        try:
            with tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "src"
                await self.deps.artifacts.extract_tar_to(source_key, source)
                await sandbox.upload(source, SRC_DIR)

            await sandbox.set_network(NetworkPolicy.PACKAGE_REGISTRIES)
            install = await sandbox.exec(
                plan.install_command, timeout=self.install_timeout, env={"CI": "true"}, cwd=SRC_DIR
            )
            sections.append(_section(plan.install_command, install))
            if not install.ok:
                return await self._fail("install", install, sections, log_key)

            await sandbox.set_network(NetworkPolicy.NONE)  # the build must not reach out
            build = await sandbox.exec(
                plan.build_command,
                timeout=self.build_timeout,
                env={"CI": "true", **approval.env},
                cwd=SRC_DIR,
            )
            sections.append(_section(plan.build_command, build))
            if not build.ok:
                return await self._fail("build", build, sections, log_key)

            return await self._collect_output(ctx, plan, sandbox, sections, log_key)
        finally:
            await sandbox.destroy()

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
            if not (plan.install_command and _INSTALL_COMMANDS.match(plan.install_command)):
                return Fail("invalid_plan", "The install command in the plan is not allowed.")
            if not (plan.build_command and _BUILD_COMMANDS.match(plan.build_command)):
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
