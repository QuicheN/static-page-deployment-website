"""Step 1: pin the run to a commit and snapshot its source.

Only public repositories are cloned, so the user's GitHub token is used for the API call that
resolves the branch to a SHA, and is never given to the sandbox. The sandbox has network access
only while cloning, and none while its output is read back.
"""

import shlex
import tempfile
from dataclasses import dataclass
from pathlib import Path

import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.users import get_github_token
from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.integrations.github.client import GitHubClient, is_valid_repo_name, is_valid_sha
from app.orchestrator.registry import Fail, Next, Retry, StepContext, StepResult
from app.sandbox.base import NetworkPolicy, SandboxError, SandboxLimits, SandboxProvider
from app.storage.artifacts import ArtifactStore, ArtifactStoreError, artifact_key
from app.storage.secrets import SecretStore

log = structlog.get_logger()

CLONE_TIMEOUT_SECONDS = 300
MAX_SOURCE_MB = 500
REPO_DIR = "/workspace/repo"


@dataclass
class CloneDeps:
    sessionmaker: async_sessionmaker[AsyncSession]
    secrets: SecretStore
    github: GitHubClient
    sandboxes: SandboxProvider
    artifacts: ArtifactStore
    github_base: str = "https://github.com"  # overridable for tests


class CloneStep:
    name = "clone"
    max_attempts = 3

    def __init__(self, deps: CloneDeps) -> None:
        self.deps = deps

    async def run(self, ctx: StepContext) -> StepResult:
        run = ctx.run
        if not is_valid_repo_name(run.repo_full_name):
            return Fail("invalid_config", "That repository name is not valid.")

        sha = run.commit_sha  # already pinned by an earlier try: keep it, don't re-resolve
        if sha is None:
            resolved = await self._resolve_sha(run.user_id, run.repo_full_name, run.branch)
            if not isinstance(resolved, str):
                return resolved
            sha = resolved
        if not is_valid_sha(sha):
            return Fail("unknown", "The pinned commit is not a valid SHA.")

        return await self._clone_and_store(ctx, sha)

    # ---- resolving the commit -------------------------------------------------------------

    async def _resolve_sha(self, user_id, repo: str, branch: str) -> str | Fail | Retry:
        async with self.deps.sessionmaker() as session:
            token = await get_github_token(session, self.deps.secrets, user_id)
        if token is None:
            return Fail(
                IntegrationErrorCode.AUTH_EXPIRED.value, "Please sign in with GitHub again."
            )
        try:
            return await self.deps.github.resolve_branch(token, repo, branch)
        except IntegrationError as exc:
            return _integration_result(exc)

    # ---- cloning --------------------------------------------------------------------------

    async def _clone_and_store(self, ctx: StepContext, sha: str) -> StepResult:
        repo = ctx.run.repo_full_name
        url = f"{self.deps.github_base}/{repo}.git"
        try:
            sandbox = await self.deps.sandboxes.create(SandboxLimits(wall_clock_seconds=900))
        except SandboxError as exc:
            return Retry(reason=str(exc))
        try:
            await sandbox.set_network(NetworkPolicy.GIT_HOSTS)
            clone = await sandbox.exec(
                f"git clone --filter=blob:none --no-checkout {shlex.quote(url)} {REPO_DIR}",
                timeout=CLONE_TIMEOUT_SECONDS,
            )
            if not clone.ok:
                log.info("clone_failed", run_id=str(ctx.run.id), exit_code=clone.exit_code)
                return Fail(
                    "clone_failed",
                    "Could not clone the repository. Make sure it exists and is public.",
                )
            checkout = await sandbox.exec(
                f"git -C {REPO_DIR} checkout --detach {sha}", timeout=CLONE_TIMEOUT_SECONDS
            )
            if not checkout.ok:
                return Fail("clone_failed", "That commit could not be checked out.")
            head = await sandbox.exec(f"git -C {REPO_DIR} rev-parse HEAD")
            if head.stdout.strip() != sha:
                return Fail("clone_failed", "The checked-out commit does not match the pinned one.")

            await sandbox.set_network(NetworkPolicy.NONE)  # nothing more needs the network
            size = await sandbox.exec(f"du -sm {REPO_DIR}")
            if size.ok and int(size.stdout.split()[0] or 0) > MAX_SOURCE_MB:
                return Fail("repo_too_large", f"The repository is larger than {MAX_SOURCE_MB} MB.")
            # History is not needed to build, and leaving it out keeps the archive small.
            await sandbox.exec(f"rm -rf {REPO_DIR}/.git")
            count = await sandbox.exec(f"find {REPO_DIR} -type f | wc -l")

            with tempfile.TemporaryDirectory() as tmp:
                local = Path(tmp) / "source"
                await sandbox.download_dir(REPO_DIR, local)
                key = artifact_key(ctx.run.id, self.name, ctx.attempt, "source.tar.gz")
                await self.deps.artifacts.put_dir_as_tar(key, local)
        except (SandboxError, ArtifactStoreError) as exc:
            return Retry(reason=f"{type(exc).__name__}: {exc}")
        finally:
            await sandbox.destroy()

        return Next(
            output={
                "commit_sha": sha,
                "source_artifact": key,
                "file_count": int(count.stdout.strip() or 0),
            },
            artifact_keys=[key],
            run_updates={"commit_sha": sha},
        )


def _integration_result(exc: IntegrationError) -> Fail | Retry:
    if exc.retryable:
        return Retry(after_seconds=exc.retry_after_seconds, reason=str(exc))
    return Fail(exc.code.value, str(exc))
