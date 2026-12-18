"""Fake steps and helpers shared by the orchestrator tests."""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Event, Job, Run, Step, User
from app.orchestrator.registry import Next, StepContext, StepRegistry, StepResult, WaitFor
from app.orchestrator.service import create_run
from app.orchestrator.states import STEP_FOR_STATE, Gate
from app.orchestrator.worker import Worker

Behaviour = StepResult | Callable[[StepContext], Awaitable[StepResult]]


class Crash(BaseException):
    """Simulates the worker process dying: not caught by the worker's `except Exception`."""


class ScriptedStep:
    """A fake step. Each call consumes the next behaviour; the last one repeats."""

    def __init__(self, name: str, *script: Behaviour, max_attempts: int = 3) -> None:
        self.name = name
        self.max_attempts = max_attempts
        self.script = list(script) or [Next()]
        self.calls: list[StepContext] = []

    async def run(self, ctx: StepContext) -> StepResult:
        self.calls.append(ctx)
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return item if not callable(item) else await item(ctx)


def default_steps(**overrides: ScriptedStep) -> dict[str, ScriptedStep]:
    """One fake step per pipeline step; analyze and local_check stop at their approval gates."""
    steps = {name: ScriptedStep(name) for name in STEP_FOR_STATE.values()}
    steps["analyze"] = ScriptedStep("analyze", WaitFor(Gate.PLAN, output={"plan": "v1"}))
    steps["local_check"] = ScriptedStep("local_check", WaitFor(Gate.HOST, output={"ok": True}))
    steps.update(overrides)
    return steps


def make_worker(
    sm: async_sessionmaker[AsyncSession], steps: dict[str, ScriptedStep], **kw: Any
) -> Worker:
    registry = StepRegistry()
    for step in steps.values():
        registry.register(step)
    return Worker(sm, registry, **kw)


async def drain(worker: Worker, limit: int = 50) -> int:
    n = 0
    while n < limit and await worker.run_once():
        n += 1
    return n


async def make_user(sm: async_sessionmaker[AsyncSession]) -> UUID:
    async with sm() as s, s.begin():
        user = User(github_id=1, github_login="tester")
        s.add(user)
        await s.flush()
        return user.id


async def new_run(sm: async_sessionmaker[AsyncSession], user_id: UUID) -> UUID:
    async with sm() as s, s.begin():
        return (await create_run(s, user_id, "o/r", "main")).id


async def get_run(sm: async_sessionmaker[AsyncSession], run_id: UUID) -> Run:
    async with sm() as s:
        return (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()


async def jobs(sm: async_sessionmaker[AsyncSession], run_id: UUID) -> list[Job]:
    async with sm() as s:
        return list(
            (await s.execute(select(Job).where(Job.run_id == run_id).order_by(Job.id))).scalars()
        )


async def steps_of(sm: async_sessionmaker[AsyncSession], run_id: UUID) -> list[Step]:
    async with sm() as s:
        return list(
            (await s.execute(select(Step).where(Step.run_id == run_id).order_by(Step.id))).scalars()
        )


async def event_types(sm: async_sessionmaker[AsyncSession], run_id: UUID) -> list[str]:
    async with sm() as s:
        rows = await s.execute(select(Event.type).where(Event.run_id == run_id).order_by(Event.id))
        return list(rows.scalars())


async def expire_leases(sm: async_sessionmaker[AsyncSession]) -> None:
    async with sm() as s, s.begin():
        await s.execute(
            text(
                "UPDATE jobs SET locked_until = now() - interval '1 second' WHERE status='running'"
            )
        )


async def wait_until(predicate: Callable[[], bool], within: float = 5.0) -> None:
    """Poll a plain predicate (there is no event to await) until it holds."""
    async with asyncio.timeout(within):
        while not predicate():  # noqa: ASYNC110
            await asyncio.sleep(0.01)
