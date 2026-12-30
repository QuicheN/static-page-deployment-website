"""The local_check step: build output in, report and screenshot out."""

import io
import tarfile
import uuid
from pathlib import Path

import httpx

from app.checks.browser import CheckerUnavailable, CheckReport, CheckResult
from app.orchestrator.registry import Fail, Next, Retry, RunSnapshot, StepContext
from app.steps.local_check import LocalCheckDeps, LocalCheckStep
from app.storage.artifacts import ArtifactStore

FIXTURES = Path(__file__).resolve().parents[2] / "evals" / "fixtures"


async def make_ctx(store: ArtifactStore, site: Path | None, build: dict | None = None):
    run_id = uuid.uuid4()
    store.used.append(run_id)  # type: ignore[attr-defined]
    outputs: dict = {}
    if site is not None:
        key = f"runs/{run_id}/build/1/output.tar.gz"
        await store.put_dir_as_tar(key, site)
        outputs["build"] = {"output_artifact": key}
    if build is not None:
        outputs["build"] = build
    run = RunSnapshot(run_id, uuid.uuid4(), "o/r", "main", "a" * 40, None, None, None)
    return StepContext(
        run, "local_check", 1, 1, f"{run_id}:local_check:1", outputs=outputs, approvals={}
    )


async def test_passing_site_stores_screenshot_and_report(artifact_store: ArtifactStore) -> None:
    step = LocalCheckStep(LocalCheckDeps(artifact_store))
    ctx = await make_ctx(artifact_store, FIXTURES / "check-ok")
    result = await step.run(ctx)

    assert isinstance(result, Next) and result.output and result.artifact_keys
    report = result.output["report"]
    assert report["passed"] is True
    assert (await artifact_store.get(report["screenshot_key"])).startswith(b"\x89PNG")
    stored = CheckReport.model_validate_json(
        await artifact_store.get(result.output["report_artifact"])
    )
    assert stored.screenshot_key == report["screenshot_key"]
    assert set(result.artifact_keys) == {report["screenshot_key"], result.output["report_artifact"]}


async def test_failing_site_fails_the_step_and_keeps_the_report(
    artifact_store: ArtifactStore,
) -> None:
    step = LocalCheckStep(LocalCheckDeps(artifact_store))
    result = await step.run(await make_ctx(artifact_store, FIXTURES / "check-console-error"))

    assert isinstance(result, Fail) and result.error_code == "local_check_failed"
    assert "config value missing" in result.message
    assert result.output and result.output["report"]["passed"] is False
    assert result.artifact_keys and len(result.artifact_keys) == 2  # screenshot and report


async def test_missing_build_output_is_a_permanent_failure(artifact_store: ArtifactStore) -> None:
    step = LocalCheckStep(LocalCheckDeps(artifact_store))
    for build in (None, {"output_artifact": 5}):
        ctx = await make_ctx(artifact_store, None, build)
        result = await step.run(ctx)
        assert isinstance(result, Fail) and result.error_code == "invalid_input"


async def test_build_output_that_is_gone_is_a_permanent_failure(
    artifact_store: ArtifactStore,
) -> None:
    step = LocalCheckStep(LocalCheckDeps(artifact_store))
    ctx = await make_ctx(artifact_store, None, {"output_artifact": "runs/x/build/1/nope.tar.gz"})
    result = await step.run(ctx)
    assert isinstance(result, Fail) and result.error_code == "invalid_input"


async def test_output_with_links_is_refused(artifact_store: ArtifactStore) -> None:
    ctx = await make_ctx(artifact_store, None)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        link = tarfile.TarInfo("index.html")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)
    key = f"runs/{ctx.run.id}/build/1/output.tar.gz"
    await artifact_store.put_bytes(key, buf.getvalue())
    ctx = await make_ctx(artifact_store, None, {"output_artifact": key})

    result = await LocalCheckStep(LocalCheckDeps(artifact_store)).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "unsafe_source"


async def test_missing_chromium_is_retried_not_blamed_on_the_site(
    artifact_store: ArtifactStore,
) -> None:
    async def no_chromium(url: str) -> CheckResult:
        raise CheckerUnavailable("Executable doesn't exist")

    step = LocalCheckStep(LocalCheckDeps(artifact_store, no_chromium))
    result = await step.run(await make_ctx(artifact_store, FIXTURES / "check-ok"))
    assert isinstance(result, Retry)


async def test_the_checker_is_given_a_local_url_serving_the_build(
    artifact_store: ArtifactStore,
) -> None:
    seen: list[str] = []

    async def fake(url: str) -> CheckResult:
        seen.append(url)
        async with httpx.AsyncClient() as client:  # the server is up while the checker runs
            assert "Healthy site" in (await client.get(url)).text
        return CheckResult(report=CheckReport(passed=True, url=url))

    step = LocalCheckStep(LocalCheckDeps(artifact_store, fake))
    result = await step.run(await make_ctx(artifact_store, FIXTURES / "check-ok"))
    assert isinstance(result, Next)
    assert seen and seen[0].startswith("http://127.0.0.1:")


async def test_a_site_without_an_index_page_fails_instead_of_passing_a_folder_listing(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    """A static server lists the folder with HTTP 200, so the browser check alone would pass it."""
    site = tmp_path / "site"
    site.mkdir()
    (site / "about.html").write_text("<!doctype html><title>About</title><h1>About</h1>")
    called = False

    async def checker(url: str) -> CheckResult:
        nonlocal called
        called = True
        raise AssertionError("the browser should not even be started")

    step = LocalCheckStep(LocalCheckDeps(artifact_store, checker))
    result = await step.run(await make_ctx(artifact_store, site, build=None))
    assert isinstance(result, Fail) and result.error_code == "no_index_html"
    assert "index.html" in result.message and called is False
