"""Clones a real public repository with the local Docker driver, the way the plan describes.

Needs Docker and internet access from containers. If GitHub is unreachable from the sandbox the
test skips (with the reason shown), because that is an environment limit, not a code failure.
"""

import uuid
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from app.core.config import get_settings
from app.integrations.github.client import GitHubClient
from app.orchestrator.registry import Next, RunSnapshot, StepContext
from app.sandbox.base import NetworkPolicy, SandboxLimits
from app.sandbox.local_docker import LocalDockerProvider
from app.steps.clone import CloneDeps, CloneStep
from app.storage.artifacts import ArtifactStore, make_s3_client
from app.storage.secrets import FernetSecretStore

REPO = "octocat/Hello-World"
SHA = "7fd1a60b01f91b314f59955a4e4d4e80d8edf11d"  # a fixed historic commit of this public repo


async def test_clone_a_real_public_repo_at_a_pinned_commit(tmp_path: Path) -> None:
    provider = LocalDockerProvider()

    probe = await provider.create(SandboxLimits(wall_clock_seconds=120))
    try:
        await probe.set_network(NetworkPolicy.GIT_HOSTS)
        reach = await probe.exec(f"git ls-remote https://github.com/{REPO}.git HEAD", timeout=30)
    finally:
        await probe.destroy()
    if not reach.ok:
        pytest.skip(f"GitHub is not reachable from the Docker sandbox here: {reach.stderr[:120]}")

    settings = get_settings()
    client = make_s3_client(settings)
    store = ArtifactStore(client, settings.s3_bucket)
    github = GitHubClient()
    run_id = uuid.uuid4()
    try:
        step = CloneStep(
            CloneDeps(
                sessionmaker=None,  # type: ignore[arg-type]  (unused: the commit is pre-pinned)
                secrets=FernetSecretStore(Fernet.generate_key().decode()),
                github=github,
                sandboxes=provider,
                artifacts=store,
            )
        )
        run = RunSnapshot(run_id, uuid.uuid4(), REPO, "master", SHA, None, None, None)
        result = await step.run(StepContext(run, "clone", 1, 1, f"{run_id}:clone:1"))

        assert isinstance(result, Next), result
        assert result.output["commit_sha"] == SHA  # type: ignore[index]
        await store.extract_tar_to(result.artifact_keys[0], tmp_path / "src")  # type: ignore[index]
        assert (tmp_path / "src" / "README").exists()
        assert not (tmp_path / "src" / ".git").exists()  # history is left out
    finally:
        await github.aclose()
        for obj in client.list_objects_v2(Bucket=settings.s3_bucket, Prefix=f"runs/{run_id}/").get(
            "Contents", []
        ):
            client.delete_object(Bucket=settings.s3_bucket, Key=obj["Key"])
