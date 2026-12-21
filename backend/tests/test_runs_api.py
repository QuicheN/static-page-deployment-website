import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Event, Job, Run, User
from app.orchestrator.registry import StepRegistry
from app.orchestrator.states import State
from app.orchestrator.worker import Worker

from .orch_helpers import ScriptedStep, default_steps
from .test_auth import FakeGitHubOAuth, make_client, sign_in

Sm = async_sessionmaker[AsyncSession]


@pytest.fixture
def fake_oauth() -> FakeGitHubOAuth:
    return FakeGitHubOAuth()


@pytest.fixture
async def client(sessionmaker: Sm, fake_oauth: FakeGitHubOAuth):
    """An HTTP client that has already signed in through the (faked) GitHub flow."""
    c = make_client(sessionmaker, fake_oauth)
    with respx.mock:
        await sign_in(c, fake_oauth)
    yield c
    await c.aclose()


async def test_creating_a_run_requires_sign_in(sessionmaker: Sm, fake_oauth) -> None:
    async with make_client(sessionmaker, fake_oauth) as client:
        r = await client.post("/runs", json={"repo_full_name": "o/r", "branch": "main"})
    assert r.status_code == 401
    async with sessionmaker() as s:
        assert (await s.execute(select(Run))).first() is None


async def test_creating_a_run_queues_the_clone_step(sessionmaker: Sm, client) -> None:
    r = await client.post("/runs", json={"repo_full_name": "octocat/Hello-World", "branch": "main"})
    assert r.status_code == 201
    body = r.json()
    assert body["status"] == State.CLONING and body["repo_full_name"] == "octocat/Hello-World"

    async with sessionmaker() as s:
        run = (await s.execute(select(Run))).scalar_one()
        user = (await s.execute(select(User))).scalar_one()
        job = (await s.execute(select(Job))).scalar_one()
        events = (await s.execute(select(Event.type).order_by(Event.id))).scalars().all()
    assert str(run.id) == body["id"] and run.user_id == user.id  # owned by the signed-in user
    assert (job.step_name, job.status) == ("clone", "pending")
    assert list(events) == ["run_created", "state_changed"]


@pytest.mark.parametrize(
    "payload",
    [
        {"repo_full_name": "no-slash", "branch": "main"},
        {"repo_full_name": "a/b/c", "branch": "main"},
        {"repo_full_name": "o/r;rm -rf /", "branch": "main"},
        {"repo_full_name": "o/r", "branch": ""},
        {"repo_full_name": "o/r", "branch": "--upload-pack=evil"},
        {"repo_full_name": "o/r", "branch": "a/../b"},
        {"repo_full_name": "o/r", "branch": "has space"},
        {"repo_full_name": "o/r", "branch": "x" * 300},
        {"repo_full_name": "o/r"},
        {},
    ],
)
async def test_invalid_input_is_rejected_without_creating_a_run(
    sessionmaker: Sm, client, payload: dict
) -> None:
    r = await client.post("/runs", json=payload)
    assert r.status_code == 422
    async with sessionmaker() as s:
        assert (await s.execute(select(Run))).first() is None


async def test_a_queued_run_is_picked_up_by_the_worker(sessionmaker: Sm, client) -> None:
    await client.post("/runs", json={"repo_full_name": "o/r", "branch": "main"})

    steps = default_steps(clone=ScriptedStep("clone"))
    registry = StepRegistry()
    for step in steps.values():
        registry.register(step)
    worker = Worker(sessionmaker, registry)
    while await worker.run_once():
        pass
    async with sessionmaker() as s:
        run = (await s.execute(select(Run))).scalar_one()
    assert run.status == State.AWAITING_PLAN_APPROVAL
    assert len(steps["clone"].calls) == 1
