"""The three agents, with their real v1 prompts, against the REAL Meta Model API. Opt-in.

    RUN_LIVE_LLM=1 uv run pytest tests/test_agents_live.py -s

Costs a few tenths of a cent. The build fixer test also needs Docker. Model answers vary, so the
assertions check outcomes (the build now passes, commands are on the allowlist), not wording.
"""

import json
import os
import uuid
from pathlib import Path

import pytest

from app.analysis.commands import is_allowed_build, is_allowed_install
from app.analysis.detect import analyze_source
from app.analysis.models import Confidence
from app.core.config import Settings, get_settings
from app.llm import build_gateway
from app.orchestrator.registry import Fail, Next, RunSnapshot, StepContext
from app.sandbox.local_docker import LocalDockerProvider
from app.steps.build import BuildDeps, BuildStep
from app.steps.explaining import ExplainingStep
from app.storage.artifacts import ArtifactStore
from tests.test_agent_build_fixer import broken_project
from tests.test_build_step import make_ctx, node_plan, output_files

KEY = os.environ.get("MODEL_API_KEY") or get_settings().model_api_key

pytestmark = pytest.mark.skipif(
    not (KEY and os.environ.get("RUN_LIVE_LLM") == "1"),
    reason="set RUN_LIVE_LLM=1 and MODEL_API_KEY (environment or .env) to run against the real API",
)


def gateway():  # noqa: ANN201
    return build_gateway(Settings(model_api_key=KEY))


async def test_build_fixer_repairs_a_broken_build(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    docker = LocalDockerProvider()
    docker._ensure_image()
    step = BuildStep(BuildDeps(docker, artifact_store, gateway()))
    ctx = await make_ctx(artifact_store, broken_project(tmp_path), node_plan())
    result = await step.run(ctx)

    usage = getattr(result, "usage", None)
    print(f"\nbuild fixer -> {type(result).__name__}; usage={usage}")
    if isinstance(result, Fail):
        print("message:", result.message, "\noutput:", json.dumps(result.output, default=str)[:800])
    assert isinstance(result, Next) and result.output is not None
    for fix in result.output["build_fixes"]:
        print(f"fix: {fix['title']}\n  {fix['description']}\n{fix['patch']}")
    built = await output_files(artifact_store, result, tmp_path)
    assert "built with base /" in (built / "index.html").read_text()
    assert usage is not None and usage.cost_usd is not None


async def test_analyzer_gives_a_checked_plan_for_a_project_code_cannot_read(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    from app.agents.analyzer import run_analyzer

    root = tmp_path / "repo"
    root.mkdir()
    (root / "package.json").write_text(
        json.dumps(
            {
                "name": "site",
                "scripts": {"build": "rollup -c"},
                "devDependencies": {"rollup": "^4.0.0"},
            }
        )
    )
    (root / "package-lock.json").write_text("{}")
    (root / "rollup.config.js").write_text(
        "export default { input: 'src/main.js', output: { dir: 'public/build', format: 'es' } };\n"
    )
    (root / "README.md").write_text("A small site bundled with rollup into public/build.\n")
    base = analyze_source(root)
    gw = gateway()
    meter = gw.meter()
    plan, usage = await run_analyzer(gw, meter, root, base)
    print(f"\nanalyzer: before={base.confidence}/{base.output_dir}; after={plan.model_dump()}")
    print(f"usage={usage}")
    assert plan.confidence != Confidence.HIGH
    assert plan.install_command is None or is_allowed_install(plan.install_command)
    assert plan.build_command is None or is_allowed_build(plan.build_command)


async def test_failure_explainer_writes_a_plain_explanation() -> None:
    class Failing:
        name = "local_check"
        max_attempts = 1

        async def run(self, ctx: StepContext) -> Fail:
            return Fail(
                "local_check_failed",
                "The built site did not pass the browser check: Uncaught ReferenceError: x",
                output={
                    "report": {
                        "passed": False,
                        "errors": [
                            "Uncaught ReferenceError: initMap is not defined (main.js:12)",
                            "Failed to load /assets/logo.png: 404",
                        ],
                    }
                },
            )

    run = RunSnapshot(uuid.uuid4(), uuid.uuid4(), "o/r", "main", "a" * 40, None, None, None)
    ctx = StepContext(run, "local_check", 1, 1, "key")
    result = await ExplainingStep(Failing(), gateway()).run(ctx)
    assert isinstance(result, Fail) and result.output is not None
    print("\nexplanation:", json.dumps(result.output.get("explanation"), indent=1))
    explanation = result.output["explanation"]
    assert explanation["summary"] and explanation["likely_cause"]
    assert 1 <= len(explanation["what_you_can_do"]) <= 4
    assert result.usage is not None and result.usage.cost_usd is not None
