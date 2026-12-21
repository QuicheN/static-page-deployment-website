import asyncio

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.orchestrator.registry import Fail, Next, Retry, StepContext
from app.orchestrator.service import ApprovalRejectedError, cancel_run, submit_approval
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


async def approve(sm: Sm, run_id, gate: Gate, attempt: int = 1, payload=None):
    async with sm() as s, s.begin():
        return await submit_approval(s, run_id, gate, attempt, payload or {}, None)


async def test_happy_path_through_every_state(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps()
    worker = make_worker(sessionmaker, steps)

    await drain(worker)  # clone, analyze -> waits for plan approval
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL
    assert await drain(worker) == 0  # waiting at a gate holds no job and no worker

    await approve(sessionmaker, run_id, Gate.PLAN, payload={"fixes": ["a"]})
    await drain(worker)  # apply_fixes, build, local_check -> waits for host
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_HOST

    await approve(sessionmaker, run_id, Gate.HOST, attempt=1, payload={"host": "netlify"})
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_DEPLOY_APPROVAL
    await approve(sessionmaker, run_id, Gate.DEPLOY, attempt=1)
    await drain(worker)

    run = await get_run(sessionmaker, run_id)
    assert run.status == State.DONE
    assert [s.name for s in await steps_of(sessionmaker, run_id)] == [
        "clone", "analyze", "apply_fixes", "build", "local_check",
        "deploy_preview", "live_check", "promote", "open_pr",
    ]  # fmt: skip
    assert all(s.status == "succeeded" for s in await steps_of(sessionmaker, run_id))
    assert all(j.status == "done" for j in await jobs(sessionmaker, run_id))
    types = await event_types(sessionmaker, run_id)
    assert types.count("step_started") == types.count("step_finished") == 9
    assert types[0] == "run_created"
    # later steps see earlier outputs and the approval payloads
    build_ctx = steps["build"].calls[0]
    assert build_ctx.outputs["analyze"] == {"plan": "v1"}
    assert build_ctx.approvals["plan"] == {"fixes": ["a"]}


async def test_retry_then_succeed(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    clone = ScriptedStep("clone", Retry(after_seconds=0, reason="net"), Retry(0), Next())
    worker = make_worker(sessionmaker, default_steps(clone=clone))

    await drain(worker)
    assert len(clone.calls) == 3
    assert [c.job_attempt for c in clone.calls] == [1, 2, 3]
    assert len({c.idempotency_key for c in clone.calls}) == 1  # same logical attempt
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL
    assert (await event_types(sessionmaker, run_id)).count("step_retry") == 2


async def test_backoff_delays_the_retry(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    await new_run(sessionmaker, uid)
    clone = ScriptedStep("clone", Retry(after_seconds=3600), Next())
    worker = make_worker(sessionmaker, default_steps(clone=clone))
    assert await worker.run_once() is True
    assert await worker.run_once() is False  # not available for an hour
    assert len(clone.calls) == 1


async def test_exception_in_step_is_retried_then_run_fails_after_max_attempts(
    sessionmaker: Sm,
) -> None:
    async def boom(_: StepContext):
        raise RuntimeError("kaput")

    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    clone = ScriptedStep("clone", boom, max_attempts=2)
    worker = make_worker(sessionmaker, default_steps(clone=clone), backoff_base=0.0)
    await drain(worker)

    run = await get_run(sessionmaker, run_id)
    assert run.status == State.FAILED
    assert run.error_code == "max_attempts_exceeded"
    assert "kaput" in (run.error_message or "")
    assert len(clone.calls) == 2


async def test_explicit_fail_marks_run_failed(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    build_fail = ScriptedStep("analyze", Fail("build_failed", "It did not build."))
    await drain(make_worker(sessionmaker, default_steps(analyze=build_fail)))
    run = await get_run(sessionmaker, run_id)
    assert (run.status, run.error_code) == (State.FAILED, "build_failed")


async def test_fail_records_its_output_and_artifacts_on_the_step(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    failing = ScriptedStep(
        "analyze",
        Fail(
            "build_failed",
            "It did not build.",
            output={"exit_code": 1, "log_tail": "boom"},
            artifact_keys=[f"runs/{run_id}/build/1/build.log"],
        ),
    )
    await drain(make_worker(sessionmaker, default_steps(analyze=failing)))
    row = next(s for s in await steps_of(sessionmaker, run_id) if s.name == "analyze")
    assert row.status == "failed"
    assert row.output == {
        "exit_code": 1,
        "log_tail": "boom",
        "error_code": "build_failed",
        "message": "It did not build.",
    }
    assert row.artifact_keys == [f"runs/{run_id}/build/1/build.log"]
    run = await get_run(sessionmaker, run_id)
    assert (run.status, run.error_code) == (State.FAILED, "build_failed")


async def test_unsupported_via_analyze(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    analyze = ScriptedStep(
        "analyze",
        Next(
            next_state=State.UNSUPPORTED,
            run_updates={"error_code": "needs_backend", "error_message": "Needs a server."},
        ),
    )
    await drain(make_worker(sessionmaker, default_steps(analyze=analyze)))
    run = await get_run(sessionmaker, run_id)
    assert (run.status, run.error_code) == (State.UNSUPPORTED, "needs_backend")


async def test_invalid_transition_from_step_fails_run(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    clone = ScriptedStep("clone", Next(next_state=State.BUILDING))
    await drain(make_worker(sessionmaker, default_steps(clone=clone)))
    run = await get_run(sessionmaker, run_id)
    assert (run.status, run.error_code) == (State.FAILED, "invalid_transition")


async def test_step_cannot_set_forbidden_run_fields(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    clone = ScriptedStep("clone", Next(run_updates={"status": "DONE"}))
    await drain(make_worker(sessionmaker, default_steps(clone=clone)))
    run = await get_run(sessionmaker, run_id)
    assert (run.status, run.error_code) == (State.FAILED, "invalid_run_update")


async def test_run_updates_are_applied(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    clone = ScriptedStep("clone", Next(run_updates={"commit_sha": "abc123"}))
    steps = default_steps(clone=clone)
    await drain(make_worker(sessionmaker, steps))
    assert (await get_run(sessionmaker, run_id)).commit_sha == "abc123"
    assert steps["analyze"].calls[0].run.commit_sha == "abc123"


async def test_crash_mid_step_then_another_worker_resumes(sessionmaker: Sm) -> None:
    async def die(_: StepContext):
        raise Crash()

    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    worker_a = make_worker(
        sessionmaker, default_steps(clone=ScriptedStep("clone", die)), worker_id="a"
    )
    with pytest.raises(Crash):
        await worker_a.run_once()

    # the lease is still valid, so nobody else may take the job yet
    worker_b = make_worker(sessionmaker, default_steps(), worker_id="b")
    assert await worker_b.run_once() is False

    await expire_leases(sessionmaker)
    await drain(worker_b)

    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL
    clone_rows = [s for s in await steps_of(sessionmaker, run_id) if s.name == "clone"]
    assert len(clone_rows) == 1 and clone_rows[0].status == "succeeded"  # one row, one checkpoint
    assert clone_rows[0].worker_id == "b"
    assert (await jobs(sessionmaker, run_id))[0].attempts == 2


async def test_repeated_crashes_eventually_fail_the_run(sessionmaker: Sm) -> None:
    async def die(_: StepContext):
        raise Crash()

    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps(clone=ScriptedStep("clone", die, max_attempts=2))
    for _ in range(2):
        with pytest.raises(Crash):
            await make_worker(sessionmaker, steps).run_once()
        await expire_leases(sessionmaker)
    await make_worker(sessionmaker, steps).run_once()
    run = await get_run(sessionmaker, run_id)
    assert (run.status, run.error_code) == (State.FAILED, "max_attempts_exceeded")


async def test_duplicate_side_effect_prevented_across_crash(sessionmaker: Sm) -> None:
    """A step that crashes after its side effect must not repeat it when resumed."""
    ledger: dict[str, int] = {}

    async def deploy(ctx: StepContext):
        first_time = ctx.idempotency_key not in ledger
        ledger.setdefault(ctx.idempotency_key, 0)
        if first_time:
            ledger[ctx.idempotency_key] += 1  # the external side effect
        if ctx.job_attempt == 1:
            raise Crash()  # dies after the side effect, before the checkpoint
        return Next()

    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps(clone=ScriptedStep("clone", deploy))
    with pytest.raises(Crash):
        await make_worker(sessionmaker, steps).run_once()
    await expire_leases(sessionmaker)
    await drain(make_worker(sessionmaker, steps))

    assert list(ledger.values()) == [1]
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL


async def test_stale_lease_result_is_discarded(sessionmaker: Sm) -> None:
    """Worker A is slow, loses its lease, worker B finishes the step; A must not double-apply."""
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(_: StepContext):
        started.set()
        await release.wait()
        return Next(output={"from": "a"})

    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    worker_a = make_worker(
        sessionmaker, default_steps(clone=ScriptedStep("clone", slow)), worker_id="a"
    )
    task = asyncio.create_task(worker_a.run_once())
    await started.wait()

    await expire_leases(sessionmaker)
    worker_b = make_worker(
        sessionmaker, default_steps(clone=ScriptedStep("clone", Next(output={"from": "b"}))),
        worker_id="b",
    )  # fmt: skip
    await worker_b.run_once()  # B takes over and finishes clone
    release.set()
    await task  # A finishes late and is ignored

    clone_rows = [s for s in await steps_of(sessionmaker, run_id) if s.name == "clone"]
    assert [(s.output, s.worker_id) for s in clone_rows] == [({"from": "b"}, "b")]
    types = await event_types(sessionmaker, run_id)
    assert types.count("step_finished") == 1
    assert len([j for j in await jobs(sessionmaker, run_id) if j.step_name == "analyze"]) == 1


async def test_cancel_while_step_runs_discards_result(sessionmaker: Sm) -> None:
    started, release = asyncio.Event(), asyncio.Event()

    async def slow(_: StepContext):
        started.set()
        await release.wait()
        return Next()

    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    worker = make_worker(sessionmaker, default_steps(clone=ScriptedStep("clone", slow)))
    task = asyncio.create_task(worker.run_once())
    await started.wait()
    async with sessionmaker() as s, s.begin():
        assert await cancel_run(s, run_id) is True
    release.set()
    await task

    assert (await get_run(sessionmaker, run_id)).status == State.CANCELLED
    assert [j.status for j in await jobs(sessionmaker, run_id)] == ["cancelled"]
    assert await cancel_run_again(sessionmaker, run_id) is False


async def cancel_run_again(sm: Sm, run_id) -> bool:
    async with sm() as s, s.begin():
        return await cancel_run(s, run_id)


async def test_two_workers_never_claim_the_same_job(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    for _ in range(6):
        await new_run(sessionmaker, uid)
    steps_a, steps_b = default_steps(), default_steps()
    a = make_worker(sessionmaker, steps_a, worker_id="a")
    b = make_worker(sessionmaker, steps_b, worker_id="b")
    await asyncio.gather(drain(a), drain(b))
    assert len(steps_a["clone"].calls) + len(steps_b["clone"].calls) == 6
    assert len(steps_a["analyze"].calls) + len(steps_b["analyze"].calls) == 6


# ---- approvals --------------------------------------------------------------------------------


async def test_approval_rejected_when_not_at_that_gate(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)  # still CLONING
    with pytest.raises(ApprovalRejectedError) as exc:
        await approve(sessionmaker, run_id, Gate.PLAN)
    assert exc.value.code == "not_awaiting_gate"

    await drain(make_worker(sessionmaker, default_steps()))
    with pytest.raises(ApprovalRejectedError) as exc:
        await approve(sessionmaker, run_id, Gate.DEPLOY)  # wrong gate
    assert exc.value.code == "not_awaiting_gate"


async def test_stale_approval_rejected(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    await drain(make_worker(sessionmaker, default_steps()))
    with pytest.raises(ApprovalRejectedError) as exc:
        await approve(sessionmaker, run_id, Gate.PLAN, attempt=7)
    assert exc.value.code == "stale_approval"
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL


async def test_double_approval_only_advances_once(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    await drain(make_worker(sessionmaker, default_steps()))
    results = await asyncio.gather(
        approve(sessionmaker, run_id, Gate.PLAN),
        approve(sessionmaker, run_id, Gate.PLAN),
        return_exceptions=True,
    )
    assert sum(isinstance(r, ApprovalRejectedError) for r in results) == 1
    assert len([j for j in await jobs(sessionmaker, run_id) if j.step_name == "apply_fixes"]) == 1


async def test_wait_for_creates_no_job(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    await drain(make_worker(sessionmaker, default_steps()))
    assert [j.status for j in await jobs(sessionmaker, run_id)] == ["done", "done"]
