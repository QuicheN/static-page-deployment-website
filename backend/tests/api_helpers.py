"""Helpers for the API tests: signed-in clients for several users, runs parked at gates."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import httpx
import respx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.analysis.models import AnalysisPlan, Fix, Framework, PackageManager
from app.orchestrator.registry import Next, WaitFor
from app.orchestrator.states import Gate
from app.storage.artifacts import ArtifactStore

from .orch_helpers import ScriptedStep, default_steps, drain, make_worker
from .test_auth import FakeGitHubOAuth, make_client, sign_in

Sm = async_sessionmaker[AsyncSession]


@asynccontextmanager
async def signed_in(
    sm: Sm,
    login: str = "octocat",
    gh_id: int = 583231,
    artifacts: ArtifactStore | None = None,
    host_http: httpx.AsyncClient | None = None,
) -> AsyncIterator[httpx.AsyncClient]:
    """An HTTP client signed in (through the faked GitHub flow) as one user."""
    fake = FakeGitHubOAuth()
    client = make_client(sm, fake, artifacts=artifacts, host_http=host_http)
    with respx.mock:
        response = await sign_in(client, fake, login=login, gh_id=gh_id)
        assert response.status_code == 302
    try:
        yield client
    finally:
        await client.aclose()


def plan(**kw: Any) -> AnalysisPlan:
    values: dict[str, Any] = {
        "framework": Framework.VITE,
        "package_manager": PackageManager.NPM,
        "install_command": "npm ci",
        "build_command": "npm run build",
        "output_dir": "dist",
        "required_public_env_vars": ["VITE_SITE_NAME"],
        "proposed_fixes": [Fix(id="base-path", title="Base path", description="d", patch="p")],
    } | kw
    return AnalysisPlan(**values)


async def create_run(client: httpx.AsyncClient) -> UUID:
    r = await client.post("/runs", json={"repo_full_name": "o/r", "branch": "main"})
    assert r.status_code == 201, r.text
    return UUID(r.json()["id"])


async def run_to_plan_gate(
    sm: Sm,
    client: httpx.AsyncClient,
    *,
    clone_artifacts: list[str] | None = None,
    the_plan: AnalysisPlan | None = None,
) -> UUID:
    """Create a run and let fake steps carry it to the plan approval gate."""
    run_id = await create_run(client)
    steps = default_steps(
        clone=ScriptedStep("clone", Next(output={"source": "x"}, artifact_keys=clone_artifacts)),
        analyze=ScriptedStep(
            "analyze",
            WaitFor(Gate.PLAN, output={"plan": (the_plan or plan()).model_dump(mode="json")}),
        ),
    )
    await drain(make_worker(sm, steps))
    return run_id


async def connect_netlify(client: httpx.AsyncClient, token: str) -> httpx.Response:
    return await client.post("/hosts/netlify/connect", json={"token": token})


async def approve_gate(
    client: httpx.AsyncClient, run_id: UUID, gate: str, payload: dict[str, Any]
) -> httpx.Response:
    detail = (await client.get(f"/runs/{run_id}")).json()
    assert detail["awaiting"]["gate"] == gate, detail["status"]
    return await client.post(
        f"/runs/{run_id}/approvals/{gate}",
        json={"step_attempt": detail["awaiting"]["step_attempt"], "payload": payload},
    )


async def run_to_host_gate(sm: Sm, client: httpx.AsyncClient) -> UUID:
    """Plan approved; fake steps carry the run to the host gate."""
    run_id = await run_to_plan_gate(sm, client)
    assert (await approve_gate(client, run_id, "plan", {})).status_code == 200
    steps = default_steps(local_check=ScriptedStep("local_check", WaitFor(Gate.HOST)))
    await drain(make_worker(sm, steps))
    return run_id
