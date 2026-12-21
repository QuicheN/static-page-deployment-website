"""Model usage reported by a step lands on its row, and later steps are told what the run has
already used (the gateway enforces the per-run budget from that number)."""

from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.llm.usage import Usage
from app.orchestrator.registry import Fail, Next, Retry, WaitFor
from app.orchestrator.service import submit_approval
from app.orchestrator.states import Gate, State

from .orch_helpers import (
    ScriptedStep,
    default_steps,
    drain,
    get_run,
    make_user,
    make_worker,
    new_run,
    steps_of,
)

Sm = async_sessionmaker[AsyncSession]


def usage(inp: int = 1000, out: int = 500, cost: str | None = "0.003375") -> Usage:
    return Usage("muse-spark-1.3", "v3", inp, out, Decimal(cost) if cost is not None else None)


async def test_usage_is_recorded_on_the_step_row(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps(clone=ScriptedStep("clone", Next(usage=usage())))

    await drain(make_worker(sessionmaker, steps))

    clone, analyze = (await steps_of(sessionmaker, run_id))[:2]
    assert (clone.model, clone.prompt_version) == ("muse-spark-1.3", "v3")
    assert (clone.input_tokens, clone.output_tokens) == (1000, 500)
    assert clone.cost_usd == Decimal("0.003375")
    # A step that reports nothing leaves the columns empty.
    assert (analyze.model, analyze.input_tokens, analyze.output_tokens, analyze.cost_usd) == (
        None, None, None, None,
    )  # fmt: skip


async def test_a_failed_step_still_records_what_it_spent(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps(
        clone=ScriptedStep("clone", Fail("agent_output_invalid", "no", usage=usage(300, 200)))
    )

    await drain(make_worker(sessionmaker, steps))

    (clone,) = await steps_of(sessionmaker, run_id)
    assert clone.status == "failed"
    assert (clone.input_tokens, clone.output_tokens) == (300, 200)
    assert (await get_run(sessionmaker, run_id)).status == State.FAILED


async def test_a_retried_step_adds_up_every_attempt(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps(
        clone=ScriptedStep(
            "clone",
            Retry(after_seconds=0, reason="rate limited", usage=usage(100, 50, "0.001")),
            Next(usage=usage(200, 80, "0.002")),
        )
    )

    await drain(make_worker(sessionmaker, steps))

    (clone, *_) = await steps_of(sessionmaker, run_id)
    assert clone.status == "succeeded"
    assert (clone.input_tokens, clone.output_tokens) == (300, 130)
    assert clone.cost_usd == Decimal("0.003")


async def test_usage_without_a_price_records_tokens_but_no_cost(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps(clone=ScriptedStep("clone", Next(usage=usage(cost=None))))

    await drain(make_worker(sessionmaker, steps))

    (clone, *_) = await steps_of(sessionmaker, run_id)
    assert clone.input_tokens == 1000 and clone.cost_usd is None


async def test_later_steps_are_told_how_many_tokens_the_run_has_used(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    run_id = await new_run(sessionmaker, uid)
    steps = default_steps(
        clone=ScriptedStep("clone", Next(usage=usage(1000, 500))),
        analyze=ScriptedStep("analyze", WaitFor(Gate.PLAN, usage=usage(2000, 100))),
    )
    worker = make_worker(sessionmaker, steps)

    await drain(worker)  # clone, then analyze, which waits for the plan approval
    async with sessionmaker() as s, s.begin():
        await submit_approval(s, run_id, Gate.PLAN, 1, {}, None)
    await drain(worker)  # apply_fixes, build, local_check

    assert steps["clone"].calls[0].llm_tokens_used == 0
    assert steps["analyze"].calls[0].llm_tokens_used == 1500
    assert steps["apply_fixes"].calls[0].llm_tokens_used == 3600  # 1500 + 2100


async def test_another_runs_usage_is_not_counted(sessionmaker: Sm) -> None:
    uid = await make_user(sessionmaker)
    first = await new_run(sessionmaker, uid)
    steps = default_steps(clone=ScriptedStep("clone", Next(usage=usage(5000, 5000))))
    worker = make_worker(sessionmaker, steps)
    await drain(worker)

    second = await new_run(sessionmaker, uid)
    await drain(worker)

    assert first != second
    # The second run's clone step is the second call; it must start from zero.
    assert steps["clone"].calls[1].run.id == second
    assert steps["clone"].calls[1].llm_tokens_used == 0
