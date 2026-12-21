import asyncio
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import get_settings
from app.orchestrator.states import STEP_FOR_STATE
from app.worker_main import build_registry, run_worker

from .orch_helpers import make_user, new_run

Sm = async_sessionmaker[AsyncSession]
BACKEND = Path(__file__).resolve().parents[1]


async def test_every_pipeline_step_is_registered(sessionmaker: Sm) -> None:
    async with httpx.AsyncClient() as http:
        registry = build_registry(get_settings(), sessionmaker, http)
    for state, step_name in STEP_FOR_STATE.items():
        step = registry.for_state(state)
        assert step is not None and step.name == step_name, f"no step for {state}"


async def test_the_worker_stops_cleanly_when_told_to(sessionmaker: Sm) -> None:
    stop = asyncio.Event()
    task = asyncio.create_task(run_worker(get_settings(), stop, sessionmaker))
    await asyncio.sleep(0.3)
    assert not task.done()
    stop.set()
    await asyncio.wait_for(task, 5)


async def test_a_started_worker_picks_up_a_queued_run(sessionmaker: Sm) -> None:
    """The clone step fails fast here (no GitHub sign-in stored), which proves the real clone
    step was reached through the real wiring."""
    from sqlalchemy import select

    from app.db.models import Run

    run_id = await new_run(sessionmaker, await make_user(sessionmaker))
    stop = asyncio.Event()
    task = asyncio.create_task(run_worker(get_settings(), stop, sessionmaker))
    try:
        async with asyncio.timeout(15):
            while True:
                async with sessionmaker() as s:
                    run = (await s.execute(select(Run).where(Run.id == run_id))).scalar_one()
                if run.status == "FAILED":
                    break
                await asyncio.sleep(0.1)
    finally:
        stop.set()
        await asyncio.wait_for(task, 5)
    assert run.error_code == "auth_expired"


def test_the_module_can_be_started_and_stopped_as_a_process(migrated_database_url: str) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.worker_main"],
        cwd=BACKEND,
        env={**os.environ, "DATABASE_URL": migrated_database_url},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        time.sleep(3)
        assert proc.poll() is None, proc.stdout.read() if proc.stdout else "exited early"
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=15) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
