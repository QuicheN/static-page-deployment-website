"""A fixture site from "run created" to live on a (fake) Netlify, driven through the API.

Real: the HTTP API, worker, analyze/apply/build steps with Docker, the browser checks with
Chromium, the object store, the Netlify adapter. Faked: GitHub (the clone step copies a fixture
folder) and Netlify itself (`FakeNetlify`, which serves back what was uploaded for the live check).
"""

import tempfile
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.checks.browser import CheckResult, run_check
from app.checks.static_server import serve_directory
from app.integrations.hosts.netlify import NetlifyAdapter
from app.orchestrator.registry import StepRegistry
from app.orchestrator.states import State
from app.orchestrator.worker import Worker
from app.sandbox.local_docker import LocalDockerProvider
from app.steps.analyze import AnalyzeDeps, AnalyzeStep
from app.steps.apply_fixes import ApplyFixesDeps, ApplyFixesStep
from app.steps.build import BuildDeps, BuildStep
from app.steps.deploy_preview import DeployPreviewStep
from app.steps.host_common import HostDeps
from app.steps.live_check import LiveCheckStep
from app.steps.local_check import LocalCheckDeps, LocalCheckStep
from app.steps.open_pr import SkipOpenPrStep
from app.steps.promote import PromoteStep
from app.storage.artifacts import ArtifactStore
from app.storage.secrets import FernetSecretStore

from .api_helpers import approve_gate, connect_netlify, signed_in
from .fake_netlify import TOKEN, FakeNetlify
from .orch_helpers import drain, get_run, steps_of
from .test_auth import make_settings
from .test_pipeline_phase5 import FIXTURES, FixtureClone

Sm = async_sessionmaker[AsyncSession]


def serving_checker(fake: FakeNetlify, tamper=None):
    """A live checker that opens a deploy's files in the real browser, as its URL would serve."""

    async def check(url: str) -> CheckResult:
        deploy_id = (urlsplit(url).hostname or "").split("--")[0]
        files = fake.deploy_files(deploy_id)
        if tamper:
            files = tamper(files)
        with tempfile.TemporaryDirectory() as tmp:
            for path, content in files.items():
                target = Path(tmp) / path.lstrip("/")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content)
            with serve_directory(Path(tmp)) as base:
                return await run_check(base + "/")

    return check


def make_worker(
    sm: Sm,
    store: ArtifactStore,
    fixture: Path,
    fake: FakeNetlify,
    tamper=None,
) -> Worker:
    secrets = FernetSecretStore(make_settings().secret_encryption_key)
    provider = LocalDockerProvider()
    provider._ensure_image()

    def adapter(host: str, token: str) -> NetlifyAdapter:
        return NetlifyAdapter(token, fake.client(), poll_interval=0)

    hosts = HostDeps(sm, secrets, store, adapter_factory=adapter)
    registry = StepRegistry()
    for step in (
        FixtureClone(store, fixture),
        AnalyzeStep(AnalyzeDeps(sm, store)),
        ApplyFixesStep(ApplyFixesDeps(store)),
        BuildStep(BuildDeps(provider, store)),
        LocalCheckStep(LocalCheckDeps(store)),
        DeployPreviewStep(hosts),
        LiveCheckStep(store, serving_checker(fake, tamper)),
        PromoteStep(hosts),
        SkipOpenPrStep(),
    ):
        registry.register(step)
    return Worker(sm, registry, backoff_base=0.0)


async def start_run(client: httpx.AsyncClient, store: ArtifactStore) -> UUID:
    r = await client.post("/runs", json={"repo_full_name": "o/fixture", "branch": "main"})
    assert r.status_code == 201
    run_id = UUID(r.json()["id"])
    store.used.append(run_id)  # type: ignore[attr-defined]
    return run_id


async def to_deploy_gate(
    client: httpx.AsyncClient,
    worker: Worker,
    run_id: UUID,
    env: dict[str, str] | None = None,
    site: str = "fixture-site",
) -> None:
    await drain(worker)  # clone, analyze
    r = await approve_gate(client, run_id, "plan", {"fix_ids": [], "env": env or {}})
    assert r.status_code == 200, r.text
    await drain(worker)  # apply fixes, build, local check
    assert (await connect_netlify(client, TOKEN)).status_code == 200
    r = await approve_gate(client, run_id, "host", {"host": "netlify"})
    assert r.status_code == 200, r.text
    r = await approve_gate(client, run_id, "deploy", {"host": "netlify", "site_name": site})
    assert r.status_code == 200, r.text


async def test_vite_app_goes_live_through_the_api(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    fake = FakeNetlify()
    async with signed_in(sessionmaker, artifacts=artifact_store, host_http=fake.client()) as client:
        worker = make_worker(sessionmaker, artifact_store, FIXTURES / "vite-app", fake)
        run_id = await start_run(client, artifact_store)
        await drain(worker)
        await approve_gate(
            client, run_id, "plan", {"fix_ids": [], "env": {"VITE_SITE_NAME": "Live Co"}}
        )
        await drain(worker)

        # Everything so far ran locally: nothing may have been sent to the host.
        assert (await client.get(f"/runs/{run_id}")).json()["status"] == State.AWAITING_HOST
        assert fake.requests == []
        await connect_netlify(client, TOKEN)
        before_approval = len(fake.requests)
        await approve_gate(client, run_id, "host", {"host": "netlify"})
        assert len(fake.requests) == before_approval  # choosing a host uploads nothing
        await approve_gate(client, run_id, "deploy", {"host": "netlify", "site_name": "live-co"})
        assert fake.count("POST", r"/deploys$") == 0  # approval alone uploads nothing either
        await drain(worker)

        body = (await client.get(f"/runs/{run_id}")).json()

    assert body["status"] == State.DONE, body.get("error_message")
    assert body["live_url"] == "https://live-co.netlify.app"
    assert body["host"] == "netlify" and body["site_name"] == "live-co"
    steps = {s["name"]: s for s in body["steps"]}
    assert [s["name"] for s in body["steps"]] == [
        "clone", "analyze", "apply_fixes", "build", "local_check",
        "deploy_preview", "live_check", "promote", "open_pr",
    ]  # fmt: skip
    assert all(s["status"] == "succeeded" for s in steps.values())

    site = fake.site_by_name("live-co")
    assert site.published is not None
    assert site.published == steps["deploy_preview"]["output"]["deploy_id"]  # the previewed deploy
    files = fake.deploy_files(site.published)
    assert files["/_redirects"] == b"/*    /index.html   200\n"  # single-page app routing
    assert b"Live Co" in b"".join(c for p, c in files.items() if p.endswith(".js"))
    assert steps["live_check"]["output"]["report"]["passed"] is True
    assert steps["open_pr"]["output"]["skipped"] is True


async def test_plain_html_site_goes_live_without_spa_rules(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    fake = FakeNetlify()
    async with signed_in(sessionmaker, artifacts=artifact_store, host_http=fake.client()) as client:
        worker = make_worker(sessionmaker, artifact_store, FIXTURES / "plain-html", fake)
        run_id = await start_run(client, artifact_store)
        await to_deploy_gate(client, worker, run_id, site="plain-co")
        await drain(worker)
        status = (await client.get(f"/runs/{run_id}")).json()["status"]
    assert status == State.DONE
    files = fake.deploy_files(fake.site_by_name("plain-co").published or "")
    assert "/index.html" in files and "/_redirects" not in files


async def test_a_failed_live_check_leaves_the_previous_site_untouched(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    fake = FakeNetlify()
    old = fake.add_site("live-co", published_files={"/index.html": b"<h1>Old site</h1>"})
    old_deploy = old.published

    def break_the_scripts(files: dict[str, bytes]) -> dict[str, bytes]:
        return {p: c for p, c in files.items() if not p.endswith(".js")}  # a missing asset

    async with signed_in(sessionmaker, artifacts=artifact_store, host_http=fake.client()) as client:
        worker = make_worker(
            sessionmaker, artifact_store, FIXTURES / "vite-app", fake, tamper=break_the_scripts
        )
        run_id = await start_run(client, artifact_store)
        await to_deploy_gate(client, worker, run_id, site="live-co")
        await drain(worker)
        body = (await client.get(f"/runs/{run_id}")).json()

    assert body["status"] == State.FAILED and body["error_code"] == "live_check_failed"
    assert "Your live site was not changed" in body["error_message"]
    assert fake.site_by_name("live-co").published == old_deploy  # still the old version
    assert fake.count("POST", r"/restore$") == 0  # promote never ran
    names = [s["name"] for s in body["steps"]]
    assert "promote" not in names and names[-1] == "live_check"
    report = body["steps"][-1]["output"]["report"]
    assert report["passed"] is False and report["screenshot_key"]


async def test_a_token_revoked_before_the_deploy_stops_with_a_clear_reason(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    fake = FakeNetlify()
    async with signed_in(sessionmaker, artifacts=artifact_store, host_http=fake.client()) as client:
        worker = make_worker(sessionmaker, artifact_store, FIXTURES / "plain-html", fake)
        run_id = await start_run(client, artifact_store)
        await to_deploy_gate(client, worker, run_id, site="plain-co")
        fake.token = "nfp_revoked"  # the user revoked it on Netlify in the meantime
        await drain(worker)
    run = await get_run(sessionmaker, run_id)
    assert run.status == State.FAILED and run.error_code == "auth_expired"
    assert fake.deploys == {}  # nothing was uploaded
    assert all(s.published is None for s in fake.sites.values())


async def test_a_rate_limit_is_retried_and_the_run_still_finishes(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    fake = FakeNetlify()
    async with signed_in(sessionmaker, artifacts=artifact_store, host_http=fake.client()) as client:
        worker = make_worker(sessionmaker, artifact_store, FIXTURES / "plain-html", fake)
        run_id = await start_run(client, artifact_store)
        await to_deploy_gate(client, worker, run_id, site="plain-co")
        fake.fail("POST", r"/deploys$", httpx.Response(429, headers={"Retry-After": "0"}))
        await drain(worker)
        await drain(worker)  # the retry is queued for a moment later
    run = await get_run(sessionmaker, run_id)
    assert run.status == State.DONE
    deploy_steps = [s for s in await steps_of(sessionmaker, run_id) if s.name == "deploy_preview"]
    assert len(deploy_steps) == 1 and deploy_steps[0].status == "succeeded"
    assert fake.count("POST", r"/deploys$") == 2  # the refused call and the one that worked
    assert len(fake.deploys) == 1


@pytest.mark.parametrize("fixture", ["needs-backend"])
async def test_a_site_that_needs_a_backend_never_reaches_a_host(
    sessionmaker: Sm, artifact_store: ArtifactStore, fixture: str
) -> None:
    fake = FakeNetlify()
    async with signed_in(sessionmaker, artifacts=artifact_store, host_http=fake.client()) as client:
        worker = make_worker(sessionmaker, artifact_store, FIXTURES / fixture, fake)
        run_id = await start_run(client, artifact_store)
        await drain(worker)
        status = (await client.get(f"/runs/{run_id}")).json()["status"]
    assert status == State.UNSUPPORTED and fake.requests == []
