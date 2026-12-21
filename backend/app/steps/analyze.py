"""Step 2: work out how to build the project, or that we cannot.

Deterministic code only (the agent fallback arrives in Phase 11). The result is cached by commit
SHA, so re-running the same commit never re-reads the source.
"""

import asyncio
import tempfile
from dataclasses import dataclass
from pathlib import Path

import structlog
from pydantic import ValidationError
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analysis.detect import analyze_source
from app.analysis.models import AnalysisPlan, Confidence
from app.db.models import AnalysisCache
from app.orchestrator.registry import Fail, Next, Retry, StepContext, StepResult, WaitFor
from app.orchestrator.states import Gate, State
from app.storage.artifacts import ArtifactNotFoundError, ArtifactStore, ArtifactStoreError

log = structlog.get_logger()

# Bump when the analyzer's behaviour changes, so stale cached plans are ignored.
ANALYZER_VERSION = 1


@dataclass
class AnalyzeDeps:
    sessionmaker: async_sessionmaker[AsyncSession]
    artifacts: ArtifactStore


class AnalyzeStep:
    name = "analyze"
    max_attempts = 3

    def __init__(self, deps: AnalyzeDeps) -> None:
        self.deps = deps

    async def run(self, ctx: StepContext) -> StepResult:
        sha = ctx.run.commit_sha
        if not sha:
            return Fail("unknown", "The run has no pinned commit to analyse.")

        plan = await self._cached(ctx.run.repo_full_name, sha)
        from_cache = plan is not None
        if plan is None:
            source_key = (ctx.outputs.get("clone") or {}).get("source_artifact")
            if not isinstance(source_key, str):
                return Fail("unknown", "The clone step left no source to analyse.")
            try:
                plan = await self._analyse(source_key)
            except ArtifactNotFoundError:
                return Fail("unknown", "The cloned source is missing from storage.")
            except ArtifactStoreError as exc:
                return Retry(reason=str(exc))
            await self._store(ctx.run.repo_full_name, sha, plan)

        output = {"plan": plan.model_dump(mode="json"), "from_cache": from_cache}
        if not plan.supported:
            return Next(
                next_state=State.UNSUPPORTED,
                output=output,
                run_updates={"error_code": "unsupported", "error_message": plan.unsupported_reason},
            )
        if plan.confidence == Confidence.LOW:
            return Fail(
                "analysis_inconclusive",
                "We could not work out how to build this project yet.",
                output=output,
            )
        return WaitFor(Gate.PLAN, output=output)

    # ---- helpers --------------------------------------------------------------------------

    async def _analyse(self, source_key: str) -> AnalysisPlan:
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source"
            await self.deps.artifacts.extract_tar_to(source_key, source)
            return await asyncio.to_thread(analyze_source, source)

    async def _cached(self, repo: str, sha: str) -> AnalysisPlan | None:
        async with self.deps.sessionmaker() as session:
            row = await session.get(AnalysisCache, (repo, sha))
        if row is None or row.result.get("analyzer_version") != ANALYZER_VERSION:
            return None
        try:
            return AnalysisPlan.model_validate(row.result["plan"])
        except (KeyError, ValidationError):
            log.warning("analysis_cache_entry_unusable", repo=repo, sha=sha)
            return None

    async def _store(self, repo: str, sha: str, plan: AnalysisPlan) -> None:
        result = {"analyzer_version": ANALYZER_VERSION, "plan": plan.model_dump(mode="json")}
        statement = insert(AnalysisCache).values(repo_full_name=repo, commit_sha=sha, result=result)
        statement = statement.on_conflict_do_update(
            index_elements=["repo_full_name", "commit_sha"], set_={"result": result}
        )
        async with self.deps.sessionmaker() as session, session.begin():
            await session.execute(statement)
