"""Tests for the orchestrator's harder guarantees: leases, atomic checkpoints, backoff, restarts."""

import asyncio

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Job, Step
from app.orchestrator import worker as worker_module
from app.orchestrator.registry import Next, Retry, StepContext
from app.orchestrator.service import ApprovalRejectedError, submit_approval
from app.orchestrator.states import Gate, State

from .orch_helpers import (
    Crash,
    ScriptedStep,
    default_steps,
    drain,
    event_types,
    expire_leases,
    get_run,
    jobs,
    make_user,
    make_worker,
    new_run,
    steps_of,
)

Sm = async_sessionmaker[AsyncSession]


# ---- heartbeat / lease ------------------------------------------------------------------------


async def _long_step(_: StepContext):
    await asyncio.sleep(2.5)
    return Next()


async def test_heartbeat_keeps_the_lease_alive_during_a_long_step(sessionmaker: Sm) -> None:
    """The step outlives its 1s lease; only the heartbeat stops another worker taking the job."""
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    a = make_worker(
        sessionmaker,
        default_steps(clone=ScriptedStep("clone", _long_step)),
        worker_id="a",
        lease_seconds=1.0,
    )
    b_steps = default_steps()
    b = make_worker(sessionmaker, b_steps, worker_id="b", lease_seconds=1.0)

    task = asyncio.create_task(a.run_once())
    await asyncio.sleep(1.8)  # well past the original lease
    assert await b.run_once() is False
    assert b_steps["clone"].calls == []
    await task

    assert (await get_run(sessionmaker, run_id)).status == State.ANALYZING
    assert (await jobs(sessionmaker, run_id))[0].attempts == 1  # never re-claimed


async def test_without_heartbeat_the_job_is_taken_over(sessionmaker: Sm) -> None:
    """Control for the test above: with the heartbeat off, the same setup loses the job."""
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    a = make_worker(
        sessionmaker,
        default_steps(clone=ScriptedStep("clone", _long_step)),
        worker_id="a",
        lease_seconds=1.0,
    )
    a.heartbeat_interval = 3600
    b_steps = default_steps()
    b = make_worker(sessionmaker, b_steps, worker_id="b", lease_seconds=1.0)

    task = asyncio.create_task(a.run_once())
    await asyncio.sleep(1.8)
    assert await b.run_once() is True  # B took over the expired lease
    assert len(b_steps["clone"].calls) == 1
    await task  # A's late result is discarded

    assert len([s for s in await steps_of(sessionmaker, run_id) if s.name == "clone"]) == 1


# ---- atomic checkpoint ------------------------------------------------------------------------


async def test_checkpoint_is_atomic(sessionmaker: Sm, monkeypatch: pytest.MonkeyPatch) -> None:
    """If anything fails while checkpointing, nothing partial is left behind, and it recovers."""
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps(clone=ScriptedStep("clone", Next(output={"x": 1})))
    worker = make_worker(sessionmaker, steps, worker_id="a")

    real_move_run = worker_module.move_run

    def exploding_move_run(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("database went away mid-commit")

    monkeypatch.setattr(worker_module, "move_run", exploding_move_run)
    with pytest.raises(RuntimeError):
        await worker.run_once()

    run = await get_run(sessionmaker, run_id)
    clone_row = (await steps_of(sessionmaker, run_id))[0]
    assert run.status == State.CLONING  # state did not advance
    assert clone_row.status == "running" and clone_row.output is None  # no checkpoint written
    assert "step_finished" not in await event_types(sessionmaker, run_id)
    assert [j.step_name for j in await jobs(sessionmaker, run_id)] == ["clone"]  # no next job

    # Recovery: the lease expires and a healthy worker redoes the step exactly once.
    monkeypatch.setattr(worker_module, "move_run", real_move_run)
    await expire_leases(sessionmaker)
    await drain(make_worker(sessionmaker, steps, worker_id="b"))
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL
    clone_rows = [s for s in await steps_of(sessionmaker, run_id) if s.name == "clone"]
    assert [(s.status, s.output) for s in clone_rows] == [("succeeded", {"x": 1})]


# ---- backoff ----------------------------------------------------------------------------------


async def _seconds_until_available(sm: Sm) -> float:
    async with sm() as s:
        row = await s.execute(
            text("SELECT extract(epoch FROM (available_at - now())) FROM jobs ORDER BY id LIMIT 1")
        )
        return float(row.scalar_one())


async def test_backoff_grows_exponentially_and_is_capped(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    await new_run(sessionmaker, uid)
    clone = ScriptedStep("clone", Retry(reason="flaky"), max_attempts=10)
    worker = make_worker(
        sessionmaker, default_steps(clone=clone), backoff_base=2.0, backoff_cap=5.0
    )

    delays = []
    for _ in range(4):
        assert await worker.run_once() is True
        delays.append(await _seconds_until_available(sessionmaker))
        async with sessionmaker() as s, s.begin():  # skip the wait so the next attempt can run
            await s.execute(text("UPDATE jobs SET available_at = now()"))

    # attempts 1..4 -> 2s, 4s, then capped at 5s (base**attempt, min with cap)
    for got, want in zip(delays, [2.0, 4.0, 5.0, 5.0], strict=True):
        assert want - 1.0 < got <= want + 0.1, delays
    assert len(clone.calls) == 4


# ---- long-running loop ------------------------------------------------------------------------


async def test_run_forever_processes_jobs_and_stops_cleanly(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    worker = make_worker(sessionmaker, default_steps(), poll_interval=0.05)
    stop = asyncio.Event()
    loop_task = asyncio.create_task(worker.run_forever(stop))

    await asyncio.sleep(0.2)  # idles happily with nothing to do
    assert not loop_task.done()

    run_id = await new_run(sessionmaker, uid)  # picked up without any nudge
    async with asyncio.timeout(5):
        # polling database state: there is no event to await
        while (await get_run(sessionmaker, run_id)).status != State.AWAITING_PLAN_APPROVAL:  # noqa: ASYNC110
            await asyncio.sleep(0.05)

    stop.set()
    async with asyncio.timeout(2):
        await loop_task  # exits promptly on stop


# ---- re-runs and approvals --------------------------------------------------------------------


async def _insert_succeeded_step(sm: Sm, run_id, name: str, attempt: int) -> None:
    async with sm() as s, s.begin():
        s.add(
            Step(
                run_id=run_id,
                name=name,
                attempt=attempt,
                status="succeeded",
                idempotency_key=f"{run_id}:{name}:{attempt}",
            )
        )


async def test_rerun_of_a_step_gets_the_next_attempt_number(sessionmaker: Sm) -> None:
    # No transition lets a step re-run yet (the build-fixer loop arrives later), so we seed the
    # earlier success directly and check how the worker numbers the next execution.
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    await _insert_succeeded_step(sessionmaker, run_id, "clone", 1)
    steps = default_steps()
    await drain(make_worker(sessionmaker, steps))
    assert steps["clone"].calls[0].attempt == 2
    assert steps["clone"].calls[0].idempotency_key == f"{run_id}:clone:2"


async def test_approval_for_an_earlier_attempt_is_stale_after_a_rerun(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    await drain(make_worker(sessionmaker, default_steps()))  # waiting at the plan gate, attempt 1
    await _insert_succeeded_step(sessionmaker, run_id, "analyze", 2)  # a newer analysis exists

    async with sessionmaker() as s, s.begin():
        with pytest.raises(ApprovalRejectedError) as exc:
            await submit_approval(s, run_id, Gate.PLAN, 1, {}, None)
    assert exc.value.code == "stale_approval"
    async with sessionmaker() as s, s.begin():
        await submit_approval(s, run_id, Gate.PLAN, 2, {}, None)  # the current attempt is accepted
    assert (await get_run(sessionmaker, run_id)).status == State.APPLYING_FIXES


# ---- smaller guarantees -----------------------------------------------------------------------


async def test_job_for_a_finished_run_is_skipped(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    async with sessionmaker() as s, s.begin():  # the run ended elsewhere; its job is orphaned
        await s.execute(text("UPDATE runs SET status = 'CANCELLED'"))
    steps = default_steps()
    assert await make_worker(sessionmaker, steps).run_once() is True
    assert steps["clone"].calls == []
    assert [j.status for j in await jobs(sessionmaker, run_id)] == ["cancelled"]


async def test_events_are_ordered_and_describe_the_happy_path(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    await drain(make_worker(sessionmaker, default_steps()))
    types = await event_types(sessionmaker, run_id)
    assert types == [
        "run_created",
        "state_changed",  # CREATED -> CLONING
        "step_started",
        "step_finished",
        "state_changed",  # CLONING -> ANALYZING
        "step_started",
        "step_finished",
        "state_changed",  # ANALYZING -> AWAITING_PLAN_APPROVAL
    ]


async def test_same_step_attempt_cannot_be_recorded_twice(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    await _insert_succeeded_step(sessionmaker, run_id, "build", 1)
    with pytest.raises(IntegrityError):
        await _insert_succeeded_step(sessionmaker, run_id, "build", 1)
    async with sessionmaker() as s:
        count = len((await s.execute(select(Step).where(Step.name == "build"))).scalars().all())
    assert count == 1


async def test_crash_does_not_leak_heartbeat_task(sessionmaker: Sm) -> None:
    """After a worker dies mid-step, no heartbeat keeps extending its dead lease."""

    async def die(_: StepContext):
        raise Crash()

    uid = await make_user(sessionmaker)
    await new_run(sessionmaker, uid)
    worker = make_worker(
        sessionmaker, default_steps(clone=ScriptedStep("clone", die)), lease_seconds=0.6
    )
    with pytest.raises(Crash):
        await worker.run_once()
    await asyncio.sleep(0.8)  # > lease and > several heartbeat intervals
    async with sessionmaker() as s:
        job = (await s.execute(select(Job))).scalar_one()
        expired = await s.scalar(text("SELECT locked_until < now() FROM jobs"))
    assert job.status == "running" and expired is True  # lease was allowed to lapse
