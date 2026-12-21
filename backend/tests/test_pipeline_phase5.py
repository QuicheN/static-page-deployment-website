"""Analyze -> approve -> apply fixes -> build, run through the real worker, steps, Docker
sandbox and object store. Only clone (needs GitHub) and local_check (Phase 6) are stand-ins."""

from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.orchestrator.registry import Next, Step, StepContext, StepRegistry, StepResult, WaitFor
from app.orchestrator.service import submit_approval
from app.orchestrator.states import Gate, State
from app.orchestrator.worker import Worker
from app.sandbox.local_docker import LocalDockerProvider
from app.steps.analyze import AnalyzeDeps, AnalyzeStep
from app.steps.apply_fixes import ApplyFixesDeps, ApplyFixesStep
from app.steps.build import BuildDeps, BuildStep
from app.steps.local_check import LocalCheckDeps, LocalCheckStep
from app.storage.artifacts import ArtifactStore, artifact_key

from .orch_helpers import drain, get_run, make_user, new_run, steps_of

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"
SHA = "d" * 40
Sm = async_sessionmaker[AsyncSession]


class FixtureClone:
    """Stands in for the clone step: 'clones' a fixture directory instead of using GitHub."""

    name = "clone"
    max_attempts = 1

    def __init__(self, store: ArtifactStore, fixture: Path) -> None:
        self.store, self.fixture = store, fixture

    async def run(self, ctx: StepContext) -> StepResult:
        key = artifact_key(ctx.run.id, "clone", ctx.attempt, "source.tar.gz")
        await self.store.put_dir_as_tar(key, self.fixture)
        return Next(
            output={"commit_sha": SHA, "source_artifact": key},
            artifact_keys=[key],
            run_updates={"commit_sha": SHA},
        )


class StopAtHost:
    name = "local_check"
    max_attempts = 1

    async def run(self, ctx: StepContext) -> StepResult:
        return WaitFor(Gate.HOST, output={"stub": True})


def make_worker(
    sm: Sm, store: ArtifactStore, fixture: Path, local_check: Step | None = None
) -> Worker:
    registry = StepRegistry()
    registry.register(FixtureClone(store, fixture))
    registry.register(AnalyzeStep(AnalyzeDeps(sm, store)))
    registry.register(ApplyFixesStep(ApplyFixesDeps(store)))
    provider = LocalDockerProvider()
    provider._ensure_image()
    registry.register(BuildStep(BuildDeps(provider, store)))
    registry.register(local_check or StopAtHost())
    return Worker(sm, registry)


async def start(
    sm: Sm, store: ArtifactStore, fixture: Path, local_check: Step | None = None
) -> tuple[Worker, UUID]:
    uid = await make_user(sm)
    run_id = await new_run(sm, uid)
    store.used.append(run_id)  # type: ignore[attr-defined]
    return make_worker(sm, store, fixture, local_check), run_id


def out(step: Any) -> dict[str, Any]:
    assert step.output is not None
    return step.output


async def approve(sm: Sm, run_id: UUID, payload: dict[str, Any]) -> None:
    async with sm() as s, s.begin():
        await submit_approval(s, run_id, Gate.PLAN, 1, payload, None)


async def test_vite_app_goes_from_source_to_a_built_site(
    sessionmaker: Sm, artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    worker, run_id = await start(sessionmaker, artifact_store, FIXTURES / "vite-app")

    await drain(worker)  # clone, analyze
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL
    assert await drain(worker) == 0  # nothing runs until the user approves

    await approve(sessionmaker, run_id, {"fix_ids": [], "env": {"VITE_SITE_NAME": "E2E Co"}})
    await drain(worker)  # apply_fixes, build, local_check

    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_HOST
    steps = {s.name: s for s in await steps_of(sessionmaker, run_id)}
    assert all(s.status == "succeeded" for s in steps.values())
    build_out = out(steps["build"])
    assert build_out["has_index_html"] is True

    built = tmp_path / "built"
    await artifact_store.extract_tar_to(build_out["output_artifact"], built)
    bundle = "".join(p.read_text() for p in (built / "assets").glob("*.js"))
    assert "E2E Co" in bundle  # the approved value, and only because it was approved


async def test_unapproved_env_value_never_reaches_the_build(
    sessionmaker: Sm, artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    worker, run_id = await start(sessionmaker, artifact_store, FIXTURES / "vite-app")
    await drain(worker)
    await approve(sessionmaker, run_id, {"fix_ids": [], "env": {}})
    await drain(worker)

    steps = {s.name: s for s in await steps_of(sessionmaker, run_id)}
    built = tmp_path / "built"
    await artifact_store.extract_tar_to(out(steps["build"])["output_artifact"], built)
    assert "E2E Co" not in "".join(p.read_text() for p in (built / "assets").glob("*.js"))


async def test_site_needing_a_backend_stops_as_unsupported(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    worker, run_id = await start(sessionmaker, artifact_store, FIXTURES / "needs-backend")
    await drain(worker)
    run = await get_run(sessionmaker, run_id)
    assert run.status == State.UNSUPPORTED
    assert run.error_code == "unsupported"
    assert [s.name for s in await steps_of(sessionmaker, run_id)] == ["clone", "analyze"]


async def test_broken_build_fails_the_run_with_the_reason(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    worker, run_id = await start(sessionmaker, artifact_store, FIXTURES / "broken-build")
    await drain(worker)
    await approve(sessionmaker, run_id, {"fix_ids": [], "env": {}})
    await drain(worker)
    run = await get_run(sessionmaker, run_id)
    assert run.status == State.FAILED and run.error_code == "build_failed"
    build = {s.name: s for s in await steps_of(sessionmaker, run_id)}["build"]
    assert "does-not-exist" in out(build)["log_tail"]


# ---- the same pipeline with the real local check (Phase 6) ----------------------------------


async def test_vite_app_passes_the_local_check_and_waits_for_a_host(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    check = LocalCheckStep(LocalCheckDeps(artifact_store))
    worker, run_id = await start(sessionmaker, artifact_store, FIXTURES / "vite-app", check)
    await drain(worker)
    await approve(sessionmaker, run_id, {"fix_ids": [], "env": {"VITE_SITE_NAME": "E2E Co"}})
    await drain(worker)

    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_HOST
    steps = {s.name: s for s in await steps_of(sessionmaker, run_id)}
    report = out(steps["local_check"])["report"]
    assert report["passed"] is True and report["errors"] == []
    shot = await artifact_store.get(report["screenshot_key"])
    assert shot.startswith(b"\x89PNG")


async def test_site_with_a_broken_asset_fails_at_the_local_check(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    check = LocalCheckStep(LocalCheckDeps(artifact_store))
    worker, run_id = await start(
        sessionmaker, artifact_store, FIXTURES / "check-broken-asset", check
    )
    await drain(worker)
    await approve(sessionmaker, run_id, {"fix_ids": [], "env": {}})
    await drain(worker)

    run = await get_run(sessionmaker, run_id)
    assert run.status == State.FAILED and run.error_code == "local_check_failed"
    steps = {s.name: s for s in await steps_of(sessionmaker, run_id)}
    assert "missing-site.css" in "".join(out(steps["local_check"])["report"]["errors"])
