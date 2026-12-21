"""Run endpoints: listing, detail, approvals, cancel and artifact links, and who may use them."""

import uuid

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.db.models import Approval, Job, Run
from app.orchestrator.registry import Next, WaitFor
from app.orchestrator.states import Gate, State
from app.storage.artifacts import ArtifactStore

from .api_helpers import create_run, run_to_plan_gate, signed_in
from .orch_helpers import ScriptedStep, default_steps, drain, get_run, jobs, make_worker
from .test_auth import FakeGitHubOAuth, make_client

Sm = async_sessionmaker[AsyncSession]
PLAN_OK = {"fix_ids": ["base-path"], "env": {"VITE_SITE_NAME": "Acme"}}


async def approvals(sm: Sm, run_id: uuid.UUID) -> list[Approval]:
    async with sm() as s:
        rows = await s.execute(select(Approval).where(Approval.run_id == run_id))
        return list(rows.scalars())


# ---- list and detail --------------------------------------------------------------------------


async def test_list_shows_only_my_runs_newest_first(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as me, signed_in(sessionmaker, "other", 2) as other:
        first, second = await create_run(me), await create_run(me)
        theirs = await create_run(other)
        mine = (await me.get("/runs")).json()
        assert [r["id"] for r in mine] == [str(second), str(first)]
        assert str(theirs) not in str(mine)
        assert [r["id"] for r in (await other.get("/runs")).json()] == [str(theirs)]


async def test_list_paginates(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        ids = [str(await create_run(client)) for _ in range(3)]
        page1 = (await client.get("/runs", params={"limit": 2})).json()
        page2 = (await client.get("/runs", params={"limit": 2, "offset": 2})).json()
    assert [r["id"] for r in page1 + page2] == ids[::-1]


@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 101}, {"offset": -1}])
async def test_list_rejects_bad_paging(sessionmaker: Sm, params: dict) -> None:
    async with signed_in(sessionmaker) as client:
        assert (await client.get("/runs", params=params)).status_code == 422


async def test_detail_shows_steps_and_the_approval_it_waits_for(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client, clone_artifacts=["runs/x/a.tar.gz"])
        body = (await client.get(f"/runs/{run_id}")).json()
    assert body["status"] == State.AWAITING_PLAN_APPROVAL
    assert body["awaiting"] == {"gate": "plan", "step_attempt": 1}
    assert [(s["name"], s["status"]) for s in body["steps"]] == [
        ("clone", "succeeded"),
        ("analyze", "succeeded"),
    ]
    assert body["steps"][0]["artifact_keys"] == ["runs/x/a.tar.gz"]
    assert body["steps"][1]["output"]["plan"]["framework"] == "vite"
    assert "input" not in body["steps"][0]  # internal step inputs are not exposed


async def test_detail_of_a_running_run_waits_for_nothing(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await create_run(client)
        body = (await client.get(f"/runs/{run_id}")).json()
    assert body["awaiting"] is None and body["steps"] == []


# ---- approvals ----------------------------------------------------------------------------------


async def test_plan_approval_moves_the_run_on(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        r = await client.post(
            f"/runs/{run_id}/approvals/plan", json={"step_attempt": 1, "payload": PLAN_OK}
        )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == State.APPLYING_FIXES and r.json()["awaiting"] is None
    [approval] = await approvals(sessionmaker, run_id)
    assert approval.payload == PLAN_OK and approval.gate == "plan"
    assert approval.approved_by is not None
    assert [j.step_name for j in await jobs(sessionmaker, run_id)][-1] == "apply_fixes"


async def test_plan_approval_payload_is_normalised(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        r = await client.post(
            f"/runs/{run_id}/approvals/plan", json={"step_attempt": 1, "payload": {}}
        )
    assert r.status_code == 200
    [approval] = await approvals(sessionmaker, run_id)
    assert approval.payload == {"fix_ids": [], "env": {}}  # what the build step expects


@pytest.mark.parametrize(
    "payload",
    [
        {"fix_ids": ["no-such-fix"]},
        {"fix_ids": ["base-path", "base-path"]},
        {"env": {"VITE_OTHER": "x"}},  # public name, but the project does not use it
        {"env": {"SECRET_KEY": "x"}},  # not a public variable name at all
        {"env": {"VITE_SITE_NAME": "line\nbreak"}},
        {"fix_ids": "base-path"},
        {"unexpected": 1, "fix_ids": 5},
    ],
)
async def test_plan_approval_must_match_the_plan(sessionmaker: Sm, payload: dict) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        r = await client.post(
            f"/runs/{run_id}/approvals/plan", json={"step_attempt": 1, "payload": payload}
        )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "invalid_approval"
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL
    assert await approvals(sessionmaker, run_id) == []


async def test_stale_approval_is_rejected(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        r = await client.post(
            f"/runs/{run_id}/approvals/plan", json={"step_attempt": 7, "payload": PLAN_OK}
        )
    assert r.status_code == 409 and r.json()["detail"]["code"] == "stale_approval"
    assert (await get_run(sessionmaker, run_id)).status == State.AWAITING_PLAN_APPROVAL


async def test_approval_for_the_wrong_gate_is_rejected(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        for gate in ("host", "deploy"):
            r = await client.post(
                f"/runs/{run_id}/approvals/{gate}", json={"step_attempt": 1, "payload": {}}
            )
            assert r.status_code == 409
            assert r.json()["detail"]["code"] == "not_awaiting_gate"
    assert await approvals(sessionmaker, run_id) == []


async def test_approving_twice_records_one_approval(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        body = {"step_attempt": 1, "payload": PLAN_OK}
        first = await client.post(f"/runs/{run_id}/approvals/plan", json=body)
        second = await client.post(f"/runs/{run_id}/approvals/plan", json=body)
    assert first.status_code == 200 and second.status_code == 409
    assert len(await approvals(sessionmaker, run_id)) == 1
    pending = [j for j in await jobs(sessionmaker, run_id) if j.step_name == "apply_fixes"]
    assert len(pending) == 1


@pytest.mark.parametrize(
    "body",
    [
        {"payload": {}},  # no step_attempt
        {"step_attempt": 0, "payload": {}},
        {"step_attempt": "one", "payload": {}},
        {"step_attempt": 1, "payload": {"big": "x" * 70_000}},
        {"step_attempt": 1, "payload": []},
    ],
)
async def test_malformed_approval_bodies_are_rejected(sessionmaker: Sm, body: dict) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        r = await client.post(f"/runs/{run_id}/approvals/plan", json=body)
    assert r.status_code == 422
    assert await approvals(sessionmaker, run_id) == []


async def test_unknown_gate_is_rejected(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        r = await client.post(
            f"/runs/{run_id}/approvals/bogus", json={"step_attempt": 1, "payload": {}}
        )
    assert r.status_code == 422


async def test_host_gate_accepts_a_payload_for_now(sessionmaker: Sm) -> None:
    """Host and deploy payloads are defined in Phase 8; until then they pass through as is."""
    async with signed_in(sessionmaker) as client:
        run_id = await run_to_plan_gate(sessionmaker, client)
        await client.post(
            f"/runs/{run_id}/approvals/plan", json={"step_attempt": 1, "payload": PLAN_OK}
        )
        steps = default_steps(local_check=ScriptedStep("local_check", WaitFor(Gate.HOST)))
        await drain(make_worker(sessionmaker, steps))
        body = (await client.get(f"/runs/{run_id}")).json()
        assert body["awaiting"]["gate"] == "host"
        r = await client.post(
            f"/runs/{run_id}/approvals/host",
            json={"step_attempt": body["awaiting"]["step_attempt"], "payload": {"host": "netlify"}},
        )
    assert r.status_code == 200 and r.json()["status"] == State.AWAITING_DEPLOY_APPROVAL


# ---- cancel -------------------------------------------------------------------------------------


async def test_cancel_ends_the_run_and_its_queued_work(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await create_run(client)
        r = await client.post(f"/runs/{run_id}/cancel")
        again = await client.post(f"/runs/{run_id}/cancel")
    assert r.status_code == 200 and r.json()["status"] == State.CANCELLED
    assert again.status_code == 200 and again.json()["status"] == State.CANCELLED
    assert {j.status for j in await jobs(sessionmaker, run_id)} == {"cancelled"}


async def test_cancel_after_the_run_finished_is_refused(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as client:
        run_id = await create_run(client)
        steps = default_steps(clone=ScriptedStep("clone", Next(next_state=State.FAILED)))
        await drain(make_worker(sessionmaker, steps))
        assert (await get_run(sessionmaker, run_id)).status == State.FAILED
        r = await client.post(f"/runs/{run_id}/cancel")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "already_finished"


# ---- artifacts ----------------------------------------------------------------------------------


async def test_artifact_link_downloads_the_file(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    async with signed_in(sessionmaker, artifacts=artifact_store) as client:
        run_id = await create_run(client)
        artifact_store.used.append(run_id)  # type: ignore[attr-defined]
        key = f"runs/{run_id}/local_check/1/report.json"
        await artifact_store.put_bytes(key, b'{"passed": true}')
        steps = default_steps(clone=ScriptedStep("clone", Next(artifact_keys=[key])))
        await drain(make_worker(sessionmaker, steps))

        r = await client.get(f"/runs/{run_id}/artifacts/{key}")
        assert r.status_code == 200 and r.json()["expires_in_seconds"] == 900
        async with httpx.AsyncClient() as plain:  # no cookie: the link itself carries access
            assert (await plain.get(r.json()["url"])).content == b'{"passed": true}'


async def test_only_files_a_step_produced_can_be_linked(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    async with signed_in(sessionmaker, artifacts=artifact_store) as client:
        run_id = await create_run(client)
        artifact_store.used.append(run_id)  # type: ignore[attr-defined]
        stray = f"runs/{run_id}/clone/1/stray.txt"  # in the store, but no step lists it
        await artifact_store.put_bytes(stray, b"x")
        steps = default_steps(
            clone=ScriptedStep("clone", Next(artifact_keys=[f"runs/{run_id}/clone/1/gone.txt"]))
        )
        await drain(make_worker(sessionmaker, steps))

        unlisted = await client.get(f"/runs/{run_id}/artifacts/{stray}")
        gone = await client.get(f"/runs/{run_id}/artifacts/runs/{run_id}/clone/1/gone.txt")
        other_run = await client.get(f"/runs/{run_id}/artifacts/runs/{uuid.uuid4()}/a/1/b")
        traversal = await client.get(f"/runs/{run_id}/artifacts/runs/{run_id}/../../etc/passwd")
    for r in (unlisted, gone, other_run, traversal):
        assert r.status_code == 404 and r.json()["detail"]["code"] == "artifact_not_found"


# ---- ownership ----------------------------------------------------------------------------------

ENDPOINTS = [
    ("GET", "/runs/{id}", None),
    ("GET", "/runs/{id}/events", None),
    ("POST", "/runs/{id}/cancel", None),
    ("POST", "/runs/{id}/approvals/plan", {"step_attempt": 1, "payload": PLAN_OK}),
    ("GET", "/runs/{id}/artifacts/runs/x/clone/1/a.tar.gz", None),
]


@pytest.mark.parametrize(("method", "path", "body"), ENDPOINTS)
async def test_someone_elses_run_looks_like_a_missing_run(
    sessionmaker: Sm, method: str, path: str, body: dict | None
) -> None:
    async with signed_in(sessionmaker) as owner, signed_in(sessionmaker, "intruder", 9) as other:
        run_id = await run_to_plan_gate(sessionmaker, owner)
        theirs = await other.request(method, path.format(id=run_id), json=body)
        missing = await other.request(method, path.format(id=uuid.uuid4()), json=body)
    assert theirs.status_code == missing.status_code == 404
    assert theirs.json() == missing.json()  # nothing reveals that the run exists
    run = await get_run(sessionmaker, run_id)
    assert run.status == State.AWAITING_PLAN_APPROVAL  # untouched
    assert await approvals(sessionmaker, run_id) == []


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "/runs", None),
        ("POST", "/runs", {"repo_full_name": "o/r", "branch": "main"}),
        ("GET", "/repos", None),
        ("GET", "/repos/o/r/branches", None),
        *ENDPOINTS,
    ],
)
async def test_every_endpoint_needs_sign_in(
    sessionmaker: Sm, method: str, path: str, body: dict | None
) -> None:
    async with make_client(sessionmaker, FakeGitHubOAuth()) as anon:
        r = await anon.request(method, path.format(id=uuid.uuid4()), json=body)
    assert r.status_code == 401


async def test_failed_attempts_do_not_leave_jobs_behind(sessionmaker: Sm) -> None:
    async with signed_in(sessionmaker) as owner, signed_in(sessionmaker, "intruder", 9) as other:
        run_id = await run_to_plan_gate(sessionmaker, owner)
        before = len(await jobs(sessionmaker, run_id))
        await other.post(f"/runs/{run_id}/cancel")
        await other.post(
            f"/runs/{run_id}/approvals/plan", json={"step_attempt": 1, "payload": PLAN_OK}
        )
    assert len(await jobs(sessionmaker, run_id)) == before
    async with sessionmaker() as s:
        assert (await s.scalar(select(Run.status).where(Run.id == run_id))) == (
            State.AWAITING_PLAN_APPROVAL
        )
        assert not (await s.scalars(select(Job).where(Job.status == "cancelled"))).all()
