"""The build fixer agent and its retry loop in the build step.

Model answers are recorded fixtures (no network). Builds run in real Docker sandboxes, with a tiny
project whose build script needs no registry access.
"""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from app.agents.build_fixer import UnsafeFix, vet_patch
from app.analysis.patching import make_unified_diff
from app.integrations.errors import IntegrationError, IntegrationErrorCode
from app.llm.providers.base import CompletionResponse
from app.orchestrator.registry import Fail, Next
from app.sandbox.base import NetworkPolicy
from app.sandbox.local_docker import LocalDockerProvider
from app.steps.build import BuildDeps, BuildStep
from app.storage.artifacts import ArtifactStore
from tests.llm_helpers import FakeProvider, make_gateway, reply
from tests.test_build_step import (
    Recording,
    make_ctx,
    node_plan,
    output_files,
    tiny_project,
)

BUILD_JS = """
const fs = require('fs');
const base = fs.readFileSync('base.txt', 'utf8').trim();
if (base !== '/') {
  console.error('Error: cannot resolve asset base "' + base + '"');
  process.exit(1);
}
fs.mkdirSync('dist', { recursive: true });
fs.writeFileSync('dist/index.html', '<h1>built with base ' + base + '</h1>');
"""


def broken_project(tmp_path: Path) -> Path:
    root = tiny_project(tmp_path, BUILD_JS)
    (root / "base.txt").write_text("/oops\n")
    (root / ".env").write_text("TOP_SECRET=hunter2\n")
    return root


@pytest.fixture(scope="module")
def docker() -> LocalDockerProvider:
    p = LocalDockerProvider()
    p._ensure_image()
    return p


GOOD_PATCH = make_unified_diff("base.txt", "/oops\n", "/\n")


def turn(action: str, **fields: object) -> CompletionResponse:
    return reply(json.dumps({"action": action, **fields}))


def fix_turn(
    patch: str = GOOD_PATCH, confidence: str = "high", **extra: object
) -> CompletionResponse:
    return turn(
        "propose_fix",
        diagnosis="The asset base in base.txt is wrong.",
        title="Use / as the asset base",
        description="base.txt pointed at a folder that does not exist on the host.",
        patch=patch,
        confidence=confidence,
        **extra,
    )


def make_step(
    store: ArtifactStore, sandboxes: object, fake: FakeProvider | None, tmp_path: Path
) -> BuildStep:
    gateway = make_gateway(fake, tmp_path / "prompts") if fake else None
    return BuildStep(BuildDeps(sandboxes, store, gateway))  # type: ignore[arg-type]


# ---- vetting a patch (no sandbox) ---------------------------------------------------------


def diff(path: str, new: str, old: str | None = "x\n") -> str:
    return make_unified_diff(path, old, new)


@pytest.mark.parametrize(
    "path",
    [
        "package.json",
        "package-lock.json",
        "pnpm-lock.yaml",
        "yarn.lock",
        ".npmrc",
        "sub/package.json",
        ".env",
        ".env.production",
        ".github/workflows/ci.yml",
        "node_modules/x/index.js",
    ],
)
def test_protected_files_are_refused(path: str) -> None:
    with pytest.raises(UnsafeFix, match="not a file we change"):
        vet_patch(diff(path, "y\n"))


@pytest.mark.parametrize(
    "line",
    [
        "fetch('https://evil.example/x')",
        "require('child_process').execSync('curl x')",
        "import https from 'node:https'",
        "// wget http://x",
        "base: 'https://cdn.example/'",
    ],
)
def test_network_calls_in_build_config_are_refused(line: str) -> None:
    with pytest.raises(UnsafeFix, match="network call or a command"):
        vet_patch(diff("vite.config.js", line + "\n"))
    with pytest.raises(UnsafeFix):
        vet_patch(diff("scripts/prebuild.js", line + "\n"))


def test_ordinary_source_edits_are_allowed() -> None:
    assert vet_patch(diff("src/main.js", "import './Style.css'\n")) == ["src/main.js"]
    assert vet_patch(diff("vite.config.js", "export default { base: '/' }\n")) == ["vite.config.js"]


def test_a_malformed_or_oversized_patch_is_refused() -> None:
    with pytest.raises(UnsafeFix, match="not valid"):
        vet_patch("this is not a diff")
    many = "".join(diff(f"src/f{i}.js", "y\n") for i in range(6))
    with pytest.raises(UnsafeFix, match="more than"):
        vet_patch(many)


# ---- the loop in the build step -----------------------------------------------------------


async def test_a_failing_build_is_fixed_and_rebuilt(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
) -> None:
    fake = FakeProvider(fix_turn())
    sandboxes = Recording(docker)
    ctx = await make_ctx(artifact_store, broken_project(tmp_path), node_plan())
    result = await make_step(artifact_store, sandboxes, fake, tmp_path).run(ctx)

    assert isinstance(result, Next) and result.output is not None
    built = await output_files(artifact_store, result, tmp_path)
    assert "built with base /" in (built / "index.html").read_text()
    [fix] = result.output["build_fixes"]
    assert fix["id"] == "build-fix-1" and fix["patch"] == GOOD_PATCH
    assert fix["description"] and fix["diagnosis"]
    diff_key = result.output["build_fixes_diff"]
    assert diff_key in (result.artifact_keys or [])
    assert (await artifact_store.get(diff_key)).decode() == GOOD_PATCH
    assert result.usage is not None and result.usage.input_tokens == 100
    builds = [c for c, _ in sandboxes.commands if c == "npm run build"]
    assert len(builds) == 2  # the failed build, then the build after the fix
    # the network stays cut for the rebuild: registries for install, then none, and no more changes
    assert sandboxes.network == [NetworkPolicy.PACKAGE_REGISTRIES, NetworkPolicy.NONE]
    assert sandboxes.destroyed == 1


async def test_the_model_sees_the_log_and_the_project_as_untrusted_data(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
) -> None:
    fake = FakeProvider(
        turn("read_files", files=["base.txt", ".env", "../../etc/passwd", "missing.txt"]),
        fix_turn(),
    )
    ctx = await make_ctx(artifact_store, broken_project(tmp_path), node_plan())
    result = await make_step(artifact_store, Recording(docker), fake, tmp_path).run(ctx)

    assert isinstance(result, Next)
    first = fake.requests[0].messages[-1]["content"]
    assert "cannot resolve asset base" in first and '<untrusted source="build log">' in first
    assert '<untrusted source="file list">' in first
    assert "base.txt" in first and "build.js" in first  # the model can see what exists
    assert ".env" not in first.split('source="file list">')[1].split("</untrusted>")[0]
    second = fake.requests[1].messages[-1]["content"]
    assert '<untrusted source="base.txt">' in second and "/oops" in second
    assert second.count("not available") == 3  # .env, the traversal and the missing file
    everything = json.dumps([r.messages for r in fake.requests])
    assert "hunter2" not in everything and "TOP_SECRET" not in everything


async def test_it_gives_up_after_three_attempts_and_shows_its_diagnosis(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
) -> None:
    nothing_useful = make_unified_diff("base.txt", "/oops\n", "/still-wrong\n")
    fake = FakeProvider(
        fix_turn(patch=nothing_useful),
        fix_turn(patch=make_unified_diff("base.txt", "/still-wrong\n", "/nope\n")),
        fix_turn(patch=make_unified_diff("base.txt", "/nope\n", "/never\n")),
        fix_turn(),  # a fourth answer must never be asked for
    )
    sandboxes = Recording(docker)
    ctx = await make_ctx(artifact_store, broken_project(tmp_path), node_plan())
    result = await make_step(artifact_store, sandboxes, fake, tmp_path).run(ctx)

    assert isinstance(result, Fail) and result.error_code == "build_failed"
    assert "The asset base in base.txt is wrong." in result.message
    assert result.output is not None and result.output["fix_attempts"] == 3
    log = result.output["fix_log"]  # kept so a failed run shows what each attempt concluded
    assert len(log) == 3 and all(entry["diagnosis"] and entry["outcome"] for entry in log)
    assert "the build still failed" in log[0]["outcome"]
    assert len(fake.requests) == 3
    assert len([c for c, _ in sandboxes.commands if c == "npm run build"]) == 4
    assert result.usage is not None and result.usage.input_tokens == 300
    # later attempts are told what the earlier ones did, so they do not repeat them
    third = fake.requests[2].messages[-1]["content"]
    assert "Attempt 1" in third and "Attempt 2" in third and "the build still failed" in third


async def test_a_patch_that_does_not_apply_is_recorded_and_the_next_try_goes_on(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
) -> None:
    wrong_context = make_unified_diff("base.txt", "/different\n", "/\n")
    fake = FakeProvider(fix_turn(patch=wrong_context), fix_turn())
    ctx = await make_ctx(artifact_store, broken_project(tmp_path), node_plan())
    result = await make_step(artifact_store, Recording(docker), fake, tmp_path).run(ctx)
    assert isinstance(result, Next) and result.output is not None
    assert len(result.output["build_fixes"]) == 1  # only the patch that applied is listed
    assert "not applied" in fake.requests[1].messages[-1]["content"]


@pytest.mark.parametrize(
    "answer",
    [
        turn("give_up", diagnosis="It needs a backend server."),
        fix_turn(confidence="low"),
        fix_turn(
            patch=make_unified_diff("package.json", "{}\n", '{"scripts":{"build":"curl x"}}\n')
        ),
        fix_turn(patch=""),
    ],
    ids=["gives up", "low confidence", "protected file", "empty patch"],
)
async def test_nothing_unsafe_or_unsure_is_applied(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
    answer: CompletionResponse,  # noqa: F811
) -> None:
    fake = FakeProvider(answer)
    sandboxes = Recording(docker)
    ctx = await make_ctx(artifact_store, broken_project(tmp_path), node_plan())
    result = await make_step(artifact_store, sandboxes, fake, tmp_path).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "build_failed"
    assert len(fake.requests) == 1  # it stops asking once it has nothing safe to apply
    assert len([c for c, _ in sandboxes.commands if c == "npm run build"]) == 1
    assert result.output is not None and "build_fixes" not in result.output


async def test_a_model_failure_leaves_a_plain_build_failure(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
) -> None:
    fake = FakeProvider(IntegrationError(IntegrationErrorCode.AUTH_EXPIRED, "bad key"))
    ctx = await make_ctx(artifact_store, broken_project(tmp_path), node_plan())
    result = await make_step(artifact_store, Recording(docker), fake, tmp_path).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "build_failed"
    assert result.output is not None
    assert result.output["fixer_error"] == "auth_expired"
    assert "cannot resolve asset base" in result.output["log_tail"]  # the real error is still shown


async def test_a_spent_budget_stops_the_fixer_before_it_calls_the_model(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
) -> None:
    fake = FakeProvider(fix_turn())
    ctx = replace(
        await make_ctx(artifact_store, broken_project(tmp_path), node_plan()),
        llm_tokens_used=999_999,
    )
    result = await make_step(artifact_store, Recording(docker), fake, tmp_path).run(ctx)
    assert isinstance(result, Fail) and fake.requests == []
    assert result.output is not None and result.output["fixer_error"] == "budget_exceeded"


async def test_a_build_that_times_out_is_not_sent_to_the_fixer(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
) -> None:
    root = tiny_project(tmp_path, "setTimeout(() => {}, 60000)")
    fake = FakeProvider(fix_turn())
    ctx = await make_ctx(artifact_store, root, node_plan())
    step = BuildStep(
        BuildDeps(Recording(docker), artifact_store, make_gateway(fake, tmp_path / "p")),
        build_timeout=2,
    )
    result = await step.run(ctx)
    assert isinstance(result, Fail) and fake.requests == []


async def test_a_build_that_succeeds_never_calls_the_model(
    docker: LocalDockerProvider,
    artifact_store: ArtifactStore,
    tmp_path: Path,
) -> None:
    root = broken_project(tmp_path)
    (root / "base.txt").write_text("/\n")
    fake = FakeProvider(fix_turn())
    ctx = await make_ctx(artifact_store, root, node_plan())
    result = await make_step(artifact_store, Recording(docker), fake, tmp_path).run(ctx)
    assert isinstance(result, Next) and fake.requests == []
    assert result.output is not None and "build_fixes" not in result.output
    assert result.usage is None


async def test_a_model_patch_with_wrong_line_counts_still_applies(
    docker: LocalDockerProvider, artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    """Models miscount hunk lines and line numbers; the content still has to match exactly."""
    sloppy = (
        "--- a/base.txt\n+++ b/base.txt\n@@ -7,9 +7,9 @@\n"  # wrong start and wrong counts
        "-/oops\n+/\n"
    )
    fake = FakeProvider(fix_turn(patch=sloppy))
    ctx = await make_ctx(artifact_store, broken_project(tmp_path), node_plan())
    result = await make_step(artifact_store, Recording(docker), fake, tmp_path).run(ctx)
    assert isinstance(result, Next) and result.output is not None
    assert len(result.output["build_fixes"]) == 1


def test_vetting_accepts_a_model_patch_with_wrong_counts_but_still_applies_the_rules() -> None:
    sloppy = "--- a/src/a.js\n+++ b/src/a.js\n@@ -1,9 +1,9 @@\n-x\n+y\n"
    assert vet_patch(sloppy) == ["src/a.js"]
    with pytest.raises(UnsafeFix, match="not a file we change"):
        vet_patch("--- a/package.json\n+++ b/package.json\n@@ -1,9 +1,9 @@\n-x\n+y\n")
