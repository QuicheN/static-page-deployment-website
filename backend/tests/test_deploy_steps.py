"""deploy_preview, live_check, promote and open_pr, one at a time."""

import dataclasses
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.checks.browser import CheckerUnavailable, CheckReport, CheckResult
from app.db.models import HostConnection, User
from app.integrations.hosts.base import HostCapabilities
from app.integrations.hosts.netlify import NetlifyAdapter
from app.orchestrator.registry import Fail, Next, Retry, RunSnapshot, StepContext
from app.steps.deploy_preview import DeployPreviewStep
from app.steps.host_common import HostDeps
from app.steps.live_check import LiveCheckStep
from app.steps.open_pr import SkipOpenPrStep
from app.steps.promote import PromoteStep
from app.storage.artifacts import ArtifactStore
from app.storage.secrets import FernetSecretStore

from .fake_netlify import TOKEN, FakeNetlify
from .test_auth import make_settings

Sm = async_sessionmaker[AsyncSession]
SECRETS = FernetSecretStore(make_settings().secret_encryption_key)
HOST_OK = {"host": "netlify"}
DEPLOY_OK = {"host": "netlify", "site_name": "my-site"}


async def make_user(sm: Sm, connect: bool = True) -> uuid.UUID:
    async with sm() as s, s.begin():
        user = User(github_id=1, github_login="u")
        s.add(user)
        await s.flush()
        if connect:
            s.add(
                HostConnection(
                    user_id=user.id,
                    host="netlify",
                    encrypted_token=SECRETS.encrypt(TOKEN),
                    token_hint=TOKEN[-4:],
                )
            )
        return user.id


def deps(sm: Sm, store: ArtifactStore, fake: FakeNetlify) -> HostDeps:
    return HostDeps(
        sm,
        SECRETS,
        store,
        adapter_factory=lambda host, token: NetlifyAdapter(token, fake.client(), poll_interval=0),
    )


async def ctx_for(
    user_id: uuid.UUID,
    store: ArtifactStore,
    *,
    step: str,
    site: Path | None = None,
    outputs: dict[str, Any] | None = None,
    approvals: dict[str, Any] | None = None,
    attempt: int = 1,
    run_id: uuid.UUID | None = None,
) -> StepContext:
    run_id = run_id or uuid.uuid4()
    store.used.append(run_id)  # type: ignore[attr-defined]
    all_outputs: dict[str, Any] = {"analyze": {"plan": {"framework": "plain-html"}}}
    if site is not None:
        key = f"runs/{run_id}/build/1/output.tar.gz"
        await store.put_dir_as_tar(key, site)
        all_outputs["build"] = {"output_artifact": key}
    all_outputs.update(outputs or {})
    run = RunSnapshot(run_id, user_id, "o/r", "main", "a" * 40, None, None, None)
    return StepContext(
        run,
        step,
        attempt,
        1,
        f"{run_id}:{step}:{attempt}",
        outputs=all_outputs,
        approvals={"host": HOST_OK, "deploy": DEPLOY_OK} if approvals is None else approvals,
    )


@pytest.fixture
def site_dir(tmp_path: Path) -> Path:
    root = tmp_path / "out"
    root.mkdir()
    (root / "index.html").write_text("<h1>Hi</h1>")
    return root


# ---- deploy_preview -----------------------------------------------------------------------------


async def test_preview_is_uploaded_and_described(
    sessionmaker: Sm, artifact_store: ArtifactStore, site_dir: Path
) -> None:
    fake = FakeNetlify()
    step = DeployPreviewStep(deps(sessionmaker, artifact_store, fake))
    ctx = await ctx_for(
        await make_user(sessionmaker), artifact_store, step=step.name, site=site_dir
    )
    result = await step.run(ctx)
    assert isinstance(result, Next) and result.output and result.run_updates
    assert result.output["site_name"] == "my-site" and result.output["site_existed"] is False
    assert result.output["preview_url"].startswith("https://")
    assert result.run_updates == {"host": "netlify", "site_name": "my-site"}
    assert fake.site_by_name("my-site").published is None  # not live


async def test_running_the_step_twice_makes_one_deploy(
    sessionmaker: Sm, artifact_store: ArtifactStore, site_dir: Path
) -> None:
    fake = FakeNetlify()
    step = DeployPreviewStep(deps(sessionmaker, artifact_store, fake))
    ctx = await ctx_for(
        await make_user(sessionmaker), artifact_store, step=step.name, site=site_dir
    )
    first, second = await step.run(ctx), await step.run(ctx)  # e.g. a worker died after uploading
    assert isinstance(first, Next) and isinstance(second, Next)
    assert first.output and second.output
    assert first.output["deploy_id"] == second.output["deploy_id"]
    assert len(fake.deploys) == 1


@pytest.mark.parametrize(
    "approvals",
    [
        {},
        {"host": HOST_OK},  # no deploy approval
        {"host": HOST_OK, "deploy": {"host": "netlify"}},  # no site name
        {"host": {"host": "vercel"}, "deploy": {"host": "vercel", "site_name": "x"}},
        {"host": HOST_OK, "deploy": {"host": "other", "site_name": "x"}},
    ],
)
async def test_nothing_is_uploaded_without_valid_approvals(
    sessionmaker: Sm, artifact_store: ArtifactStore, site_dir: Path, approvals: dict
) -> None:
    fake = FakeNetlify()
    step = DeployPreviewStep(deps(sessionmaker, artifact_store, fake))
    ctx = await ctx_for(
        await make_user(sessionmaker),
        artifact_store,
        step=step.name,
        site=site_dir,
        approvals=approvals,
    )
    result = await step.run(ctx)
    assert isinstance(result, Fail) and result.error_code == "invalid_approval"
    assert fake.requests == []


async def test_missing_connection_asks_the_user_to_connect_again(
    sessionmaker: Sm, artifact_store: ArtifactStore, site_dir: Path
) -> None:
    fake = FakeNetlify()
    step = DeployPreviewStep(deps(sessionmaker, artifact_store, fake))
    user = await make_user(sessionmaker, connect=False)
    result = await step.run(await ctx_for(user, artifact_store, step=step.name, site=site_dir))
    assert isinstance(result, Fail) and result.error_code == "auth_expired"
    assert "not connected" in result.message and fake.requests == []


async def test_the_users_own_connection_is_the_one_used(
    sessionmaker: Sm, artifact_store: ArtifactStore, site_dir: Path
) -> None:
    fake = FakeNetlify()
    await make_user(sessionmaker)  # someone else is connected
    async with sessionmaker() as s, s.begin():
        stranger = User(github_id=2, github_login="stranger")
        s.add(stranger)
        await s.flush()
        stranger_id = stranger.id
    step = DeployPreviewStep(deps(sessionmaker, artifact_store, fake))
    result = await step.run(
        await ctx_for(stranger_id, artifact_store, step=step.name, site=site_dir)
    )
    assert isinstance(result, Fail) and result.error_code == "auth_expired"
    assert fake.requests == []


@pytest.mark.parametrize(
    ("response", "expect"),
    [
        (httpx.Response(401), ("fail", "auth_expired")),
        (httpx.Response(402), ("fail", "quota_exceeded")),
        (httpx.Response(429, headers={"Retry-After": "40"}), ("retry", 40.0)),
        (httpx.Response(500), ("retry", None)),
    ],
)
async def test_host_errors_become_fail_or_retry(
    sessionmaker: Sm,
    artifact_store: ArtifactStore,
    site_dir: Path,
    response: httpx.Response,
    expect: tuple[str, Any],
) -> None:
    fake = FakeNetlify()
    fake.fail("GET", r"/sites/", response)
    step = DeployPreviewStep(deps(sessionmaker, artifact_store, fake))
    result = await step.run(
        await ctx_for(await make_user(sessionmaker), artifact_store, step=step.name, site=site_dir)
    )
    if expect[0] == "fail":
        assert isinstance(result, Fail) and result.error_code == expect[1]
    else:
        assert isinstance(result, Retry) and result.after_seconds == expect[1]


async def test_a_site_over_the_hosts_limits_is_refused_before_uploading(
    sessionmaker: Sm,
    artifact_store: ArtifactStore,
    site_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        NetlifyAdapter, "capabilities", classmethod(lambda cls: HostCapabilities(max_files=1))
    )
    (site_dir / "two.html").write_text("2")
    fake = FakeNetlify()
    step = DeployPreviewStep(deps(sessionmaker, artifact_store, fake))
    result = await step.run(
        await ctx_for(await make_user(sessionmaker), artifact_store, step=step.name, site=site_dir)
    )
    assert isinstance(result, Fail) and result.error_code == "host_limits"
    assert fake.requests == []


async def test_missing_build_output_is_a_permanent_failure(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    step = DeployPreviewStep(deps(sessionmaker, artifact_store, FakeNetlify()))
    ctx = await ctx_for(await make_user(sessionmaker), artifact_store, step=step.name)
    result = await step.run(ctx)
    assert isinstance(result, Fail) and result.error_code == "invalid_input"


# ---- live_check ---------------------------------------------------------------------------------


def checker_returning(passed: bool, errors: list[str] | None = None):
    async def check(url: str) -> CheckResult:
        return CheckResult(
            report=CheckReport(passed=passed, url=url, errors=errors or []), screenshot=b"\x89PNG"
        )

    return check


PREVIEW_OUT = {
    "preview_url": "https://abc--my-site.netlify.app",
    "host": "netlify",
    "site_id": "s1",
    "site_name": "my-site",
    "deploy_id": "d1",
    "site_existed": False,
    "previous_deploy_id": None,
}


async def test_live_check_passes_a_good_preview(artifact_store: ArtifactStore) -> None:
    step = LiveCheckStep(artifact_store, checker_returning(True))
    ctx = await ctx_for(
        uuid.uuid4(), artifact_store, step=step.name, outputs={"deploy_preview": PREVIEW_OUT}
    )
    result = await step.run(ctx)
    assert isinstance(result, Next) and result.output
    assert result.output["report"]["passed"] is True
    assert (await artifact_store.get(result.output["report"]["screenshot_key"])).startswith(
        b"\x89PNG"
    )


async def test_live_check_failure_says_nothing_went_live(artifact_store: ArtifactStore) -> None:
    step = LiveCheckStep(artifact_store, checker_returning(False, ["Uncaught error: boom"]))
    ctx = await ctx_for(
        uuid.uuid4(), artifact_store, step=step.name, outputs={"deploy_preview": PREVIEW_OUT}
    )
    result = await step.run(ctx)
    assert isinstance(result, Fail) and result.error_code == "live_check_failed"
    assert "live site was not changed" in result.message and "boom" in result.message
    assert result.output and result.artifact_keys


@pytest.mark.parametrize(
    "url", ["http://abc--my-site.netlify.app", "file:///etc/passwd", "javascript:alert(1)", None, 5]
)
async def test_live_check_only_opens_secure_addresses(
    artifact_store: ArtifactStore, url: Any
) -> None:
    called = []

    async def check(u: str) -> CheckResult:
        called.append(u)
        return CheckResult(report=CheckReport(passed=True, url=u))

    step = LiveCheckStep(artifact_store, check)
    out = {"deploy_preview": {**PREVIEW_OUT, "preview_url": url}}
    result = await step.run(
        await ctx_for(uuid.uuid4(), artifact_store, step=step.name, outputs=out)
    )
    assert isinstance(result, Fail) and result.error_code == "invalid_input" and called == []


async def test_live_check_retries_when_chromium_is_missing(artifact_store: ArtifactStore) -> None:
    async def missing(url: str) -> CheckResult:
        raise CheckerUnavailable("no chromium")

    step = LiveCheckStep(artifact_store, missing)
    ctx = await ctx_for(
        uuid.uuid4(), artifact_store, step=step.name, outputs={"deploy_preview": PREVIEW_OUT}
    )
    assert isinstance(await step.run(ctx), Retry)


# ---- promote ------------------------------------------------------------------------------------


async def preview_for(
    fake: FakeNetlify, site_dir: Path, user_conn_token: str = TOKEN
) -> dict[str, Any]:
    adapter = NetlifyAdapter(user_conn_token, fake.client(), poll_interval=0)
    return dataclasses.asdict(await adapter.deploy_preview("my-site", site_dir, "k"))


PASSED = {"report": {"passed": True}}


async def test_promote_makes_the_preview_live(
    sessionmaker: Sm, artifact_store: ArtifactStore, site_dir: Path
) -> None:
    fake = FakeNetlify()
    preview = await preview_for(fake, site_dir)
    step = PromoteStep(deps(sessionmaker, artifact_store, fake))
    ctx = await ctx_for(
        await make_user(sessionmaker),
        artifact_store,
        step=step.name,
        outputs={"deploy_preview": preview, "live_check": PASSED},
    )
    result = await step.run(ctx)
    assert isinstance(result, Next) and result.output and result.run_updates
    assert result.run_updates == {"live_url": "https://my-site.netlify.app"}
    assert fake.site_by_name("my-site").published == preview["deploy_id"]
    assert await step.run(ctx) == result  # repeating it changes nothing
    assert fake.count("POST", r"/restore$") == 1


@pytest.mark.parametrize("live_check", [{}, {"report": {"passed": False}}, {"report": {}}])
async def test_promote_refuses_a_preview_that_did_not_pass(
    sessionmaker: Sm, artifact_store: ArtifactStore, site_dir: Path, live_check: dict
) -> None:
    fake = FakeNetlify()
    preview = await preview_for(fake, site_dir)
    before = len(fake.requests)
    step = PromoteStep(deps(sessionmaker, artifact_store, fake))
    ctx = await ctx_for(
        await make_user(sessionmaker),
        artifact_store,
        step=step.name,
        outputs={"deploy_preview": preview, "live_check": live_check},
    )
    result = await step.run(ctx)
    assert isinstance(result, Fail) and result.error_code == "live_check_required"
    assert len(fake.requests) == before and fake.site_by_name("my-site").published is None


async def test_promote_without_a_preview_fails(
    sessionmaker: Sm, artifact_store: ArtifactStore
) -> None:
    step = PromoteStep(deps(sessionmaker, artifact_store, FakeNetlify()))
    ctx = await ctx_for(await make_user(sessionmaker), artifact_store, step=step.name)
    result = await step.run(ctx)
    assert isinstance(result, Fail) and result.error_code == "invalid_input"


async def test_promote_retries_a_rate_limit(
    sessionmaker: Sm, artifact_store: ArtifactStore, site_dir: Path
) -> None:
    fake = FakeNetlify()
    preview = await preview_for(fake, site_dir)
    fake.fail("POST", r"/restore$", httpx.Response(429, headers={"Retry-After": "3"}))
    step = PromoteStep(deps(sessionmaker, artifact_store, fake))
    ctx = await ctx_for(
        await make_user(sessionmaker),
        artifact_store,
        step=step.name,
        outputs={"deploy_preview": preview, "live_check": PASSED},
    )
    result = await step.run(ctx)
    assert isinstance(result, Retry) and result.after_seconds == 3.0
    assert fake.site_by_name("my-site").published is None


# ---- open_pr placeholder ------------------------------------------------------------------------


async def test_open_pr_is_skipped_for_now(artifact_store: ArtifactStore) -> None:
    ctx = await ctx_for(uuid.uuid4(), artifact_store, step="open_pr")
    result = await SkipOpenPrStep().run(ctx)
    assert isinstance(result, Next) and result.output and result.output["skipped"] is True
