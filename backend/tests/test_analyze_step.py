import uuid
from dataclasses import replace
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analysis.detect import analyze_source
from app.analysis.models import AnalysisPlan
from app.db.models import AnalysisCache
from app.orchestrator.registry import Fail, Next, Retry, RunSnapshot, StepContext, WaitFor
from app.orchestrator.states import Gate, State
from app.steps.analyze import ANALYZER_VERSION, AnalyzeDeps, AnalyzeStep
from app.storage.artifacts import ArtifactStore

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"
Sm = async_sessionmaker[AsyncSession]
SHA = "c" * 40
REPO = "o/fixture"


async def make_ctx(
    store: ArtifactStore, source: Path | None, sha: str | None = SHA, with_clone: bool = True
) -> StepContext:
    run_id = uuid.uuid4()
    store.used.append(run_id)  # type: ignore[attr-defined]
    outputs: dict = {}
    if source is not None and with_clone:
        key = f"runs/{run_id}/clone/1/source.tar.gz"
        await store.put_dir_as_tar(key, source)
        outputs["clone"] = {"source_artifact": key}
    run = RunSnapshot(run_id, uuid.uuid4(), REPO, "main", sha, None, None, None)
    return StepContext(run, "analyze", 1, 1, f"{run_id}:analyze:1", outputs=outputs)


def make_step(sm: Sm, store: ArtifactStore) -> AnalyzeStep:
    return AnalyzeStep(AnalyzeDeps(sm, store))


async def cached_row(sm: Sm, sha: str = SHA) -> AnalysisCache | None:
    async with sm() as s:
        return await s.get(AnalysisCache, (REPO, sha))


async def test_supported_project_waits_for_plan_approval(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    ctx = await make_ctx(artifact_store, FIXTURES / "vite-app")
    result = await make_step(sessionmaker, artifact_store).run(ctx)
    assert isinstance(result, WaitFor) and result.gate == Gate.PLAN
    assert result.output is not None and result.output["from_cache"] is False
    plan = AnalysisPlan.model_validate(result.output["plan"])
    assert plan == analyze_source(FIXTURES / "vite-app")
    assert plan.build_command == "npm run build"


async def test_result_is_cached_by_commit(sessionmaker: Sm, artifact_store: ArtifactStore) -> None:
    step = make_step(sessionmaker, artifact_store)
    first = await step.run(await make_ctx(artifact_store, FIXTURES / "vite-app"))
    row = await cached_row(sessionmaker)
    assert row is not None and row.result["analyzer_version"] == ANALYZER_VERSION
    assert isinstance(first, WaitFor)

    # Same commit again, with NO source available: it must be answered from the cache alone.
    again = await step.run(await make_ctx(artifact_store, None))
    assert isinstance(again, WaitFor) and again.output is not None
    assert again.output["from_cache"] is True
    assert again.output["plan"] == first.output["plan"]  # type: ignore[index]


async def test_a_different_commit_is_analysed_afresh(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    step = make_step(sessionmaker, artifact_store)
    await step.run(await make_ctx(artifact_store, FIXTURES / "vite-app", sha="1" * 40))
    other = await step.run(await make_ctx(artifact_store, FIXTURES / "plain-html", sha="2" * 40))
    assert isinstance(other, WaitFor) and other.output is not None
    assert other.output["from_cache"] is False
    assert other.output["plan"]["framework"] == "plain-html"


async def test_stale_or_corrupt_cache_entries_are_recomputed(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    step = make_step(sessionmaker, artifact_store)
    async with sessionmaker() as s, s.begin():
        s.add(
            AnalysisCache(
                repo_full_name=REPO, commit_sha=SHA, result={"analyzer_version": -1, "plan": {}}
            )
        )
    old = await step.run(await make_ctx(artifact_store, FIXTURES / "vite-app"))
    assert isinstance(old, WaitFor) and old.output is not None and old.output["from_cache"] is False
    assert (await cached_row(sessionmaker)).result["analyzer_version"] == ANALYZER_VERSION  # type: ignore[union-attr]

    async with sessionmaker() as s, s.begin():
        row = await s.get(AnalysisCache, (REPO, SHA))
        row.result = {"analyzer_version": ANALYZER_VERSION, "plan": {"framework": "nonsense"}}  # type: ignore[union-attr]
    fixed = await step.run(await make_ctx(artifact_store, FIXTURES / "vite-app"))
    assert isinstance(fixed, WaitFor) and fixed.output is not None
    assert fixed.output["from_cache"] is False


async def test_backend_project_goes_to_unsupported(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    ctx = await make_ctx(artifact_store, FIXTURES / "needs-backend")
    result = await make_step(sessionmaker, artifact_store).run(ctx)
    assert isinstance(result, Next) and result.next_state == State.UNSUPPORTED
    assert result.run_updates is not None and result.run_updates["error_code"] == "unsupported"
    assert "Express" in result.run_updates["error_message"]


async def test_inconclusive_analysis_fails_clearly_and_keeps_the_plan(
    sessionmaker: Sm, artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    (tmp_path / "README.md").write_text("nothing buildable here\n")
    ctx = await make_ctx(artifact_store, tmp_path)
    result = await make_step(sessionmaker, artifact_store).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "analysis_inconclusive"
    assert result.output is not None and result.output["plan"]["framework"] == "unknown"


async def test_missing_inputs_fail_instead_of_guessing(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    step = make_step(sessionmaker, artifact_store)
    no_sha = await step.run(await make_ctx(artifact_store, FIXTURES / "vite-app", sha=None))
    assert isinstance(no_sha, Fail)
    no_clone = await step.run(
        await make_ctx(artifact_store, FIXTURES / "vite-app", sha="9" * 40, with_clone=False)
    )
    assert isinstance(no_clone, Fail)

    ctx = await make_ctx(artifact_store, None, sha="8" * 40)
    ctx = replace(
        ctx, outputs={"clone": {"source_artifact": f"runs/{ctx.run.id}/clone/1/gone.tar.gz"}}
    )
    gone = await step.run(ctx)
    assert isinstance(gone, Fail) and "missing" in gone.message


async def test_a_malicious_source_archive_is_not_extracted(
    sessionmaker: Sm, artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    import io
    import tarfile

    ctx = await make_ctx(artifact_store, None, sha="7" * 40)
    key = f"runs/{ctx.run.id}/clone/1/source.tar.gz"
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        info = tarfile.TarInfo("../escaped.txt")
        info.size = 1
        tar.addfile(info, io.BytesIO(b"x"))
    await artifact_store.put_bytes(key, buf.getvalue())
    ctx = replace(ctx, outputs={"clone": {"source_artifact": key}})
    result = await make_step(sessionmaker, artifact_store).run(ctx)
    assert isinstance(result, Retry)  # refused to unpack; the worker will retry then give up
    assert await cached_row(sessionmaker, "7" * 40) is None  # nothing was cached from it


async def test_cache_rows_are_updated_not_duplicated(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    step = make_step(sessionmaker, artifact_store)
    for _ in range(2):
        await step.run(await make_ctx(artifact_store, FIXTURES / "plain-html", sha="6" * 40))
    async with sessionmaker() as s:
        rows = (
            await s.execute(select(AnalysisCache).where(AnalysisCache.commit_sha == "6" * 40))
        ).all()
    assert len(rows) == 1


@pytest.mark.parametrize(
    ("fixture", "final_state"),
    [("vite-app", State.AWAITING_PLAN_APPROVAL), ("needs-backend", State.UNSUPPORTED)],
)
async def test_through_the_worker(
    sessionmaker: Sm, artifact_store: ArtifactStore, fixture: str, final_state: State
) -> None:
    from app.db.models import Run, User
    from app.orchestrator.registry import StepRegistry
    from app.orchestrator.service import create_run
    from app.orchestrator.worker import Worker

    from .orch_helpers import ScriptedStep, default_steps

    async with sessionmaker() as s, s.begin():
        user = User(github_id=5, github_login="u")
        s.add(user)
        await s.flush()
        run = await create_run(s, user.id, REPO, "main")
        run_id = run.id
    artifact_store.used.append(run_id)  # type: ignore[attr-defined]
    key = f"runs/{run_id}/clone/1/source.tar.gz"
    await artifact_store.put_dir_as_tar(key, FIXTURES / fixture)

    from app.orchestrator.registry import Next as NextResult

    clone = ScriptedStep(
        "clone", NextResult(output={"source_artifact": key}, run_updates={"commit_sha": "5" * 40})
    )
    registry = StepRegistry()
    for name, step in default_steps(clone=clone).items():
        if name != "analyze":
            registry.register(step)
    registry.register(make_step(sessionmaker, artifact_store))
    worker = Worker(sessionmaker, registry)
    while await worker.run_once():
        pass

    async with sessionmaker() as s:
        run = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
    assert run.status == final_state
    if final_state == State.UNSUPPORTED:
        assert run.error_code == "unsupported" and "server" in (run.error_message or "")
