"""The worker loop.

A job is claimed with `SELECT ... FOR UPDATE SKIP LOCKED` and leased (`locked_until`). The step
then runs with no database lock held; a heartbeat keeps extending the lease. If the worker dies,
the lease expires and another worker claims the same job. A step's result, the run's state
change, the next job and the events are written in ONE transaction, and only if this worker
still holds the lease, so a step is checkpointed exactly once.
"""

import asyncio
import contextlib
import os
import socket
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import structlog
from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Approval, Job, Run, Step
from app.llm.usage import Usage
from app.orchestrator.events import add_event
from app.orchestrator.idempotency import step_key, succeeded_step
from app.orchestrator.registry import (
    RUN_UPDATE_FIELDS,
    Fail,
    Next,
    Retry,
    RunSnapshot,
    StepContext,
    StepRegistry,
    StepResult,
    WaitFor,
)
from app.orchestrator.registry import Step as StepProtocol
from app.orchestrator.states import (
    DEFAULT_NEXT,
    GATE_STATE,
    TERMINAL_STATES,
    InvalidTransitionError,
    State,
    check_transition,
)
from app.orchestrator.transitions import move_run

log = structlog.get_logger()


@dataclass(frozen=True)
class Claim:
    job_id: int
    run_id: UUID
    state: State
    step: StepProtocol
    ctx: StepContext


class Worker:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        registry: StepRegistry,
        *,
        worker_id: str | None = None,
        lease_seconds: float = 30.0,
        poll_interval: float = 1.0,
        backoff_base: float = 2.0,
        backoff_cap: float = 300.0,
    ) -> None:
        self.sessionmaker = sessionmaker
        self.registry = registry
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:6]}"
        self.lease = timedelta(seconds=lease_seconds)
        self.heartbeat_interval = lease_seconds / 3
        self.poll_interval = poll_interval
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap

    # ---- public ---------------------------------------------------------------------------

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            if not await self.run_once():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), self.poll_interval)

    async def run_once(self) -> bool:
        """Claim and process one job. Returns False when there was nothing to do."""
        claim = await self._claim()
        if claim is None:
            return False
        if isinstance(claim, bool):  # a job was claimed but resolved without running a step
            return True
        heartbeat = asyncio.create_task(self._heartbeat(claim.job_id, claim.run_id))
        try:
            result = await claim.step.run(claim.ctx)
        except Exception as exc:
            log.warning(
                "step_raised", step=claim.step.name, run_id=str(claim.run_id), exc_info=True
            )
            result = Retry(reason=f"{type(exc).__name__}: {exc}")
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        await self._finalize(claim, result)
        return True

    # ---- claim ----------------------------------------------------------------------------

    async def _claim(self) -> Claim | bool | None:
        async with self.sessionmaker() as session, session.begin():
            job = (
                await session.execute(
                    select(Job)
                    .where(
                        or_(
                            and_(Job.status == "pending", Job.available_at <= func.now()),
                            and_(Job.status == "running", Job.locked_until < func.now()),
                        )
                    )
                    .order_by(Job.available_at, Job.id)
                    .limit(1)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if job is None:
                return None

            job.status = "running"
            job.locked_by = self.worker_id
            job.locked_until = func.now() + self.lease
            job.attempts += 1

            run = (
                await session.execute(select(Run).where(Run.id == job.run_id).with_for_update())
            ).scalar_one()
            state = State(run.status)
            step = self.registry.for_state(state)
            if state in TERMINAL_STATES or step is None or step.name != job.step_name:
                job.status = "cancelled"
                job.locked_by = job.locked_until = None
                return True

            if job.attempts > step.max_attempts:
                self._fail_run(
                    session,
                    run,
                    job,
                    None,
                    "max_attempts_exceeded",
                    f"Step {step.name} did not finish after {step.max_attempts} attempts.",
                )
                return True

            attempt = await self._attempt_number(session, run.id, step.name)
            key = step_key(run.id, step.name, attempt)
            row = (
                await session.execute(select(Step).where(Step.idempotency_key == key))
            ).scalar_one_or_none()
            if row is None:
                row = Step(
                    run_id=run.id,
                    name=step.name,
                    attempt=attempt,
                    idempotency_key=key,
                    input={"state": state.value},
                )
                session.add(row)
            row.status = "running"
            row.worker_id = self.worker_id
            row.started_at = func.now()
            row.heartbeat_at = func.now()
            add_event(
                session,
                run.id,
                "step_started",
                f"{step.name} started",
                {"step": step.name, "attempt": attempt, "job_attempt": job.attempts},
            )
            ctx = StepContext(
                run=_snapshot(run),
                step_name=step.name,
                attempt=attempt,
                job_attempt=job.attempts,
                idempotency_key=key,
                outputs=await self._outputs(session, run.id),
                approvals=await self._approvals(session, run.id),
                llm_tokens_used=await self._tokens_used(session, run.id),
            )
            return Claim(job.id, run.id, state, step, ctx)

    @staticmethod
    async def _attempt_number(session: AsyncSession, run_id: UUID, name: str) -> int:
        done = await session.scalar(
            select(func.count())
            .select_from(Step)
            .where(Step.run_id == run_id, Step.name == name, Step.status == "succeeded")
        )
        return (done or 0) + 1

    @staticmethod
    async def _tokens_used(session: AsyncSession, run_id: UUID) -> int:
        """Model tokens every step of this run has used, so the gateway can enforce the budget."""
        used = await session.scalar(
            select(
                func.coalesce(
                    func.sum(
                        func.coalesce(Step.input_tokens, 0) + func.coalesce(Step.output_tokens, 0)
                    ),
                    0,
                )
            ).where(Step.run_id == run_id)
        )
        return int(used or 0)

    @staticmethod
    async def _outputs(session: AsyncSession, run_id: UUID) -> dict[str, dict[str, Any]]:
        rows = await session.execute(
            select(Step.name, Step.output)
            .where(Step.run_id == run_id, Step.status == "succeeded")
            .order_by(Step.id)
        )
        return {name: out or {} for name, out in rows.all()}  # later attempts overwrite earlier

    @staticmethod
    async def _approvals(session: AsyncSession, run_id: UUID) -> dict[str, dict[str, Any]]:
        rows = await session.execute(
            select(Approval.gate, Approval.payload)
            .where(Approval.run_id == run_id)
            .order_by(Approval.id)
        )
        return {gate: payload or {} for gate, payload in rows.all()}

    # ---- heartbeat ------------------------------------------------------------------------

    async def _heartbeat(self, job_id: int, run_id: UUID) -> None:
        while True:
            await asyncio.sleep(self.heartbeat_interval)
            async with self.sessionmaker() as session, session.begin():
                extended = await session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id, Job.locked_by == self.worker_id, Job.status == "running"
                    )
                    .values(locked_until=func.now() + self.lease)
                    .returning(Job.id)
                )
                if extended.first() is None:
                    return  # lease lost; _finalize will discard our result
                await session.execute(
                    update(Step)
                    .where(
                        Step.run_id == run_id,
                        Step.worker_id == self.worker_id,
                        Step.status == "running",
                    )
                    .values(heartbeat_at=func.now())
                )

    # ---- finalize -------------------------------------------------------------------------

    async def _finalize(self, claim: Claim, result: StepResult) -> None:
        async with self.sessionmaker() as session, session.begin():
            job = (
                await session.execute(select(Job).where(Job.id == claim.job_id).with_for_update())
            ).scalar_one()
            if job.status != "running" or job.locked_by != self.worker_id:
                log.warning("lease_lost_result_discarded", job_id=job.id, step=claim.step.name)
                return
            run = (
                await session.execute(select(Run).where(Run.id == claim.run_id).with_for_update())
            ).scalar_one()
            row = (
                await session.execute(
                    select(Step).where(Step.idempotency_key == claim.ctx.idempotency_key)
                )
            ).scalar_one()

            if State(run.status) != claim.state or await succeeded_step(
                session, claim.ctx.idempotency_key
            ):
                # Cancelled (or otherwise moved on) while the step ran: record nothing new.
                _record_usage(row, result.usage)  # the tokens were spent either way
                row.status = "failed"
                row.output = {"discarded": f"run is {run.status}"}
                row.finished_at = func.now()
                job.status = "cancelled"
                job.locked_by = job.locked_until = None
                return

            if isinstance(result, Retry):
                self._retry(session, run, job, row, claim, result)
            elif isinstance(result, Fail):
                self._fail_run(
                    session,
                    run,
                    job,
                    row,
                    result.error_code,
                    result.message,
                    output=result.output,
                    artifact_keys=result.artifact_keys,
                    usage=result.usage,
                )
            else:
                try:
                    self._advance(session, run, job, row, result)
                except InvalidTransitionError as exc:
                    self._fail_run(session, run, job, row, "invalid_transition", str(exc))

    def _advance(
        self, session: AsyncSession, run: Run, job: Job, row: Step, result: Next | WaitFor
    ) -> None:
        if isinstance(result, WaitFor):
            target = GATE_STATE[result.gate]
        else:
            target = result.next_state or DEFAULT_NEXT[State(run.status)]
        check_transition(State(run.status), target)  # raises before anything is written

        updates = result.run_updates or {}
        bad = set(updates) - RUN_UPDATE_FIELDS
        if bad:
            self._fail_run(
                session,
                run,
                job,
                row,
                "invalid_run_update",
                f"Step set forbidden fields: {sorted(bad)}",
            )
            return
        for field_name, value in updates.items():
            setattr(run, field_name, value)

        _record_usage(row, result.usage)
        row.status = "succeeded"
        row.output = result.output
        row.artifact_keys = result.artifact_keys
        row.finished_at = func.now()
        job.status = "done"
        job.locked_by = job.locked_until = None
        add_event(
            session,
            run.id,
            "step_finished",
            f"{row.name} finished",
            {"step": row.name, "attempt": row.attempt},
        )
        move_run(session, run, target)

    def _retry(
        self, session: AsyncSession, run: Run, job: Job, row: Step, claim: Claim, result: Retry
    ) -> None:
        if job.attempts >= claim.step.max_attempts:
            self._fail_run(
                session,
                run,
                job,
                row,
                "max_attempts_exceeded",
                f"Step {row.name} failed {job.attempts} times. Last error: {result.reason}",
            )
            return
        _record_usage(row, result.usage)
        delay = (
            result.after_seconds
            if result.after_seconds is not None
            else min(self.backoff_base**job.attempts, self.backoff_cap)
        )
        row.status = "pending"
        row.output = {"last_error": result.reason}
        job.status = "pending"
        job.available_at = func.now() + timedelta(seconds=delay)
        job.locked_by = job.locked_until = None
        add_event(
            session,
            run.id,
            "step_retry",
            f"{row.name} will retry in {delay:.0f}s",
            {
                "step": row.name,
                "job_attempt": job.attempts,
                "delay_seconds": delay,
                "reason": result.reason,
            },
        )

    def _fail_run(
        self,
        session: AsyncSession,
        run: Run,
        job: Job,
        row: Step | None,
        code: str,
        message: str,
        output: dict[str, Any] | None = None,
        artifact_keys: list[str] | None = None,
        usage: Usage | None = None,
    ) -> None:
        if row is not None:
            _record_usage(row, usage)
            row.status = "failed"
            row.output = {**(output or {}), "error_code": code, "message": message}
            row.artifact_keys = artifact_keys
            row.finished_at = func.now()
        job.status = "failed"
        job.locked_by = job.locked_until = None
        run.error_code = code
        run.error_message = message
        add_event(session, run.id, "step_failed", message, {"error_code": code})
        move_run(session, run, State.FAILED)


def _record_usage(row: Step, usage: Usage | None) -> None:
    """Put a step's model usage on its row. Tokens and cost add up, so a step that retried keeps
    what its earlier attempts spent. Usage with no known price adds tokens but no cost."""
    if usage is None:
        return
    row.model = usage.model
    row.prompt_version = usage.prompt_version
    row.input_tokens = (row.input_tokens or 0) + usage.input_tokens
    row.output_tokens = (row.output_tokens or 0) + usage.output_tokens
    if usage.cost_usd is not None:
        row.cost_usd = (row.cost_usd or Decimal(0)) + usage.cost_usd


def _snapshot(run: Run) -> RunSnapshot:
    return RunSnapshot(
        id=run.id,
        user_id=run.user_id,
        repo_full_name=run.repo_full_name,
        branch=run.branch,
        commit_sha=run.commit_sha,
        host=run.host,
        site_name=run.site_name,
        live_url=run.live_url,
    )
