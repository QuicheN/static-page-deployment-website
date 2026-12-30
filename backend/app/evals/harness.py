"""Run eval cases through the real pipeline: clone (a local folder stands in for GitHub),
analyze, plan approval, apply fixes, build in a sandbox, and the browser check.

It uses a throwaway database on the configured Postgres server, the real worker and steps, the
real object store and sandbox, and (unless agents are off) the real model gateway. Plan gates are
approved automatically the way a user who accepts every suggestion would. Each run is left at the
host gate, which is where a passing site waits for a host to be chosen.
"""

import asyncio
import contextlib
import math
import tempfile
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog
from alembic import command
from alembic.config import Config
from sqlalchemy import select, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import Settings
from app.db.models import Run, Step, User
from app.evals.compose import materialize
from app.evals.result import CaseResult, StepTiming
from app.evals.spec import CaseSpec
from app.llm import LlmGateway, build_gateway
from app.llm.config import load_models_config
from app.orchestrator.registry import (
    Next,
    StepContext,
    StepRegistry,
    StepResult,
)
from app.orchestrator.registry import Step as StepProtocol
from app.orchestrator.service import create_run, current_gate_attempt, submit_approval
from app.orchestrator.states import TERMINAL_STATES, Gate, State
from app.orchestrator.worker import Worker
from app.sandbox.factory import get_sandbox_provider
from app.steps.analyze import AnalyzeDeps, AnalyzeStep
from app.steps.apply_fixes import ApplyFixesDeps, ApplyFixesStep
from app.steps.build import BuildDeps, BuildStep
from app.steps.explaining import ExplainingStep
from app.steps.local_check import LocalCheckDeps, LocalCheckStep
from app.storage.artifacts import ArtifactStore, artifact_key, make_s3_client

log = structlog.get_logger()

BACKEND_DIR = Path(__file__).resolve().parents[2]
AT_REST = {State.AWAITING_HOST, *TERMINAL_STATES}
DUMMY_PUBLIC_VALUE = "eval"  # what stands in for each public setting a project asks for


@dataclass(frozen=True)
class HarnessConfig:
    evals_root: Path
    jobs: int = 3
    run_timeout: float = 900.0  # seconds a run may take, queueing included
    models_path: Path | None = None  # a models.yaml to use instead of the shipped one
    agents: bool = True  # False: deterministic analysis and no build fixer or explainer


class _FixtureClone:
    """Stands in for the clone step: 'clones' a prepared folder instead of using GitHub."""

    name = "clone"
    max_attempts = 1

    def __init__(self, store: ArtifactStore, sources: dict[uuid.UUID, Path]) -> None:
        self.store, self.sources = store, sources

    async def run(self, ctx: StepContext) -> StepResult:
        sha = uuid.uuid4().hex + uuid.uuid4().hex[:8]  # unique, so the analysis cache never hits
        key = artifact_key(ctx.run.id, "clone", ctx.attempt, "source.tar.gz")
        await self.store.put_dir_as_tar(key, self.sources[ctx.run.id])
        return Next(
            output={"commit_sha": sha, "source_artifact": key},
            artifact_keys=[key],
            run_updates={"commit_sha": sha},
        )


@contextlib.asynccontextmanager
async def _throwaway_database(settings: Settings) -> AsyncIterator[str]:
    name = f"evals_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(settings.database_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = make_url(settings.database_url).set(database=name).render_as_string(hide_password=False)
    try:
        cfg = Config(str(BACKEND_DIR / "alembic.ini"))
        cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        await asyncio.to_thread(command.upgrade, cfg, "head")
        yield url
    finally:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


def build_eval_gateway(settings: Settings, config: HarnessConfig) -> LlmGateway | None:
    if not config.agents:
        return None
    models = load_models_config(config.models_path) if config.models_path else None
    return build_gateway(settings, models)


def _registry(
    sm: async_sessionmaker[AsyncSession],
    store: ArtifactStore,
    settings: Settings,
    gateway: LlmGateway | None,
    sources: dict[uuid.UUID, Path],
) -> StepRegistry:
    steps: list[StepProtocol] = [
        AnalyzeStep(AnalyzeDeps(sm, store, gateway)),
        ApplyFixesStep(ApplyFixesDeps(store)),
        BuildStep(BuildDeps(get_sandbox_provider(settings), store, gateway)),
        LocalCheckStep(LocalCheckDeps(store)),
    ]
    registry = StepRegistry()
    registry.register(_FixtureClone(store, sources))
    for step in steps:
        registry.register(ExplainingStep(step, gateway) if gateway else step)
    return registry


async def _approve_plan(sm: async_sessionmaker[AsyncSession], run_id: uuid.UUID) -> None:
    """Accept every suggested fix and fill each requested public setting with a dummy value."""
    async with sm() as s, s.begin():
        analyze = (
            await s.execute(
                select(Step.output)
                .where(Step.run_id == run_id, Step.name == "analyze", Step.status == "succeeded")
                .order_by(Step.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        plan = (analyze or {}).get("plan") or {}
        payload = {
            "fix_ids": [f["id"] for f in plan.get("proposed_fixes", [])],
            "env": {n: DUMMY_PUBLIC_VALUE for n in plan.get("required_public_env_vars", [])},
        }
        attempt = await current_gate_attempt(s, run_id)
        await submit_approval(s, run_id, Gate.PLAN, attempt, payload, None)


async def _drive(
    sm: async_sessionmaker[AsyncSession], run_ids: Sequence[uuid.UUID], give_up_after: float
) -> set[uuid.UUID]:
    """Approve plans as they appear until every run is at rest. Returns the runs that finished."""
    approved: set[uuid.UUID] = set()
    finished: set[uuid.UUID] = set()
    deadline = time.monotonic() + give_up_after
    while len(finished) < len(run_ids) and time.monotonic() < deadline:
        async with sm() as s:
            rows = (await s.execute(select(Run.id, Run.status).where(Run.id.in_(run_ids)))).all()
        for run_id, status in rows:
            if run_id in finished:
                continue
            if status == State.AWAITING_PLAN_APPROVAL.value and run_id not in approved:
                approved.add(run_id)
                await _approve_plan(sm, run_id)
            elif State(status) in AT_REST:
                finished.add(run_id)
        await asyncio.sleep(1.0)
    return finished


def _seconds(step: Step) -> float:
    if step.started_at and step.finished_at:
        return max((step.finished_at - step.started_at).total_seconds(), 0.0)
    return 0.0


def collect(case_name: str, run: Run, steps: Sequence[Step], timed_out: bool) -> CaseResult:
    """Read a finished run's rows into a `CaseResult`."""
    result = CaseResult(
        name=case_name,
        status=run.status,
        error_code=run.error_code,
        error_message=run.error_message,
        timed_out=timed_out,
    )
    priced = True
    cost = 0.0
    for step in steps:
        result.steps.append(StepTiming(step.name, step.status, round(_seconds(step), 1)))
        result.seconds += _seconds(step)
        used = (step.input_tokens or 0) + (step.output_tokens or 0)
        result.input_tokens += step.input_tokens or 0
        result.output_tokens += step.output_tokens or 0
        if used:
            if step.cost_usd is None:
                priced = False
            else:
                cost += float(step.cost_usd)
        output: dict[str, Any] = step.output or {}
        if step.name == "analyze" and "plan" in output:
            plan = output.get("plan") or {}
            result.framework = plan.get("framework")
            result.output_dir = plan.get("output_dir")
            result.confidence = plan.get("confidence")
            result.proposed_fix_ids = [f["id"] for f in plan.get("proposed_fixes", [])]
            result.plan_notes = list(plan.get("notes", []))
            result.analyzer_agent_used = used > 0
        elif step.name == "apply_fixes" and step.status == "succeeded":
            result.applied_fix_ids = list(output.get("applied_fix_ids", []))
        elif step.name == "build":
            result.fix_attempts += int(output.get("fix_attempts", 0))
            result.fix_log += list(output.get("fix_log", []))
            result.fixer_error = output.get("fixer_error") or result.fixer_error
            fixes = output.get("build_fixes", [])
            result.build_fix_patches += [f.get("patch", "") for f in fixes]
            if step.status == "succeeded":
                result.build_fix_titles += [f.get("title", "") for f in fixes]
        if step.status == "failed" and "explanation" in output:
            result.explained = True
    result.cost_usd = round(cost, 6) if priced else None
    result.seconds = round(result.seconds, 1)
    return result


def _clean_artifacts(settings: Settings, run_ids: Sequence[uuid.UUID]) -> None:
    client = make_s3_client(settings)
    for run_id in run_ids:
        listing = client.list_objects_v2(Bucket=settings.s3_bucket, Prefix=f"runs/{run_id}/")
        for obj in listing.get("Contents", []):
            client.delete_object(Bucket=settings.s3_bucket, Key=obj["Key"])


async def run_cases(
    cases: Sequence[CaseSpec], config: HarnessConfig, settings: Settings
) -> tuple[list[CaseResult], dict[str, str]]:
    """Run every case. Returns the results (in order) and the model used for each role."""
    gateway = build_eval_gateway(settings, config)
    models = (
        {role: role_cfg.model for role, role_cfg in gateway.config.roles.items()} if gateway else {}
    )
    store = ArtifactStore.from_settings(settings)
    run_ids: dict[str, uuid.UUID] = {}
    with tempfile.TemporaryDirectory() as tmp:
        async with _throwaway_database(settings) as url:
            engine = create_async_engine(url)
            sm = async_sessionmaker(engine, expire_on_commit=False)
            sources: dict[uuid.UUID, Path] = {}
            try:
                async with sm() as s, s.begin():
                    user = User(github_id=1, github_login="eval")
                    s.add(user)
                    await s.flush()
                    for case in cases:
                        folder = materialize(case, config.evals_root, Path(tmp) / case.name)
                        run = await create_run(s, user.id, f"eval/{case.name}", "main")
                        run_ids[case.name] = run.id
                        sources[run.id] = folder
                registry = _registry(sm, store, settings, gateway, sources)
                stop = asyncio.Event()
                workers = [
                    asyncio.create_task(Worker(sm, registry, poll_interval=0.5).run_forever(stop))
                    for _ in range(config.jobs)
                ]
                rounds = math.ceil(len(cases) / max(config.jobs, 1))
                finished = await _drive(sm, list(run_ids.values()), config.run_timeout * rounds)
                stop.set()
                await asyncio.gather(*workers, return_exceptions=True)

                results: list[CaseResult] = []
                async with sm() as s:
                    for case in cases:
                        rid = run_ids[case.name]
                        run = (await s.execute(select(Run).where(Run.id == rid))).scalar_one()
                        steps = (
                            (
                                await s.execute(
                                    select(Step).where(Step.run_id == rid).order_by(Step.id)
                                )
                            )
                            .scalars()
                            .all()
                        )
                        results.append(collect(case.name, run, steps, rid not in finished))
            finally:
                await engine.dispose()
    await asyncio.to_thread(_clean_artifacts, settings, list(run_ids.values()))
    return results, models
