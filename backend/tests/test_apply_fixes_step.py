import uuid
from pathlib import Path

from app.analysis.detect import analyze_source
from app.analysis.models import AnalysisPlan, Fix
from app.analysis.patching import make_unified_diff
from app.orchestrator.registry import Fail, Next, RunSnapshot, StepContext
from app.steps.apply_fixes import ApplyFixesDeps, ApplyFixesStep
from app.storage.artifacts import ArtifactStore


def fix(fix_id: str, path: str, old: str, new: str) -> Fix:
    return Fix(
        id=fix_id,
        title=f"Change {path}",
        description="d",
        patch=make_unified_diff(path, old, new),
    )


async def make_ctx(
    store: ArtifactStore,
    source: Path,
    plan: AnalysisPlan,
    approval: dict | None,
    with_clone: bool = True,
) -> StepContext:
    run_id = uuid.uuid4()
    store.used.append(run_id)  # type: ignore[attr-defined]
    key = f"runs/{run_id}/clone/1/source.tar.gz"
    await store.put_dir_as_tar(key, source)
    run = RunSnapshot(run_id, uuid.uuid4(), "o/r", "main", "a" * 40, None, None, None)
    outputs: dict = {"analyze": {"plan": plan.model_dump(mode="json")}}
    if with_clone:
        outputs["clone"] = {"source_artifact": key}
    approvals = {"plan": approval} if approval is not None else {}
    return StepContext(run, "apply_fixes", 1, 1, f"{run_id}:apply_fixes:1", outputs, approvals)


def step(store: ArtifactStore) -> ApplyFixesStep:
    return ApplyFixesStep(ApplyFixesDeps(store))


async def patched_tree(store: ArtifactStore, result: Next, tmp_path: Path) -> Path:
    assert result.output is not None
    dest = tmp_path / "patched"
    await store.extract_tar_to(result.output["patched_source"], dest)
    return dest


def project(tmp_path: Path) -> Path:
    root = tmp_path / "src_tree"
    root.mkdir()
    (root / "a.txt").write_text("one\ntwo\nthree\n")
    (root / "b.txt").write_text("alpha\nbeta\n")
    return root


async def test_only_approved_fixes_are_applied(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    root = project(tmp_path)
    plan = AnalysisPlan(
        proposed_fixes=[
            fix("fix-a", "a.txt", "one\ntwo\nthree\n", "one\nTWO\nthree\n"),
            fix("fix-b", "b.txt", "alpha\nbeta\n", "alpha\nBETA\n"),
        ]
    )
    ctx = await make_ctx(artifact_store, root, plan, {"fix_ids": ["fix-a"], "env": {}})
    result = await step(artifact_store).run(ctx)

    assert isinstance(result, Next) and result.output is not None
    assert result.output["applied_fix_ids"] == ["fix-a"]
    patched = await patched_tree(artifact_store, result, tmp_path)
    assert (patched / "a.txt").read_text() == "one\nTWO\nthree\n"
    assert (patched / "b.txt").read_text() == "alpha\nbeta\n"  # fix-b was not approved
    diff = (await artifact_store.get(result.output["diff"])).decode()
    assert "TWO" in diff and "BETA" not in diff  # the stored diff shows exactly what was applied
    assert (root / "a.txt").read_text() == "one\ntwo\nthree\n"  # the original input is untouched


async def test_approving_nothing_stores_the_source_unchanged(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    root = project(tmp_path)
    plan = AnalysisPlan(proposed_fixes=[fix("fix-a", "a.txt", "one\ntwo\nthree\n", "x\n")])
    ctx = await make_ctx(artifact_store, root, plan, {"fix_ids": [], "env": {}})
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Next) and result.output is not None
    assert result.output["applied_fix_ids"] == []
    patched = await patched_tree(artifact_store, result, tmp_path)
    assert (patched / "a.txt").read_text() == "one\ntwo\nthree\n"
    assert (await artifact_store.get(result.output["diff"])) == b""


async def test_fixes_that_touch_the_same_file_apply_in_plan_order(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    root = project(tmp_path)
    plan = AnalysisPlan(
        proposed_fixes=[
            fix("first", "a.txt", "one\ntwo\nthree\n", "ONE\ntwo\nthree\n"),
            fix("second", "a.txt", "ONE\ntwo\nthree\n", "ONE\ntwo\nTHREE\n"),
        ]
    )
    ctx = await make_ctx(artifact_store, root, plan, {"fix_ids": ["second", "first"], "env": {}})
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Next)
    patched = await patched_tree(artifact_store, result, tmp_path)
    assert (patched / "a.txt").read_text() == "ONE\ntwo\nTHREE\n"


async def test_real_fix_from_the_analyzer_round_trips(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    root = tmp_path / "vite_base"
    root.mkdir()
    (root / "package.json").write_text(
        '{"scripts":{"build":"vite build"},"devDependencies":{"vite":"7"}}'
    )
    (root / "package-lock.json").write_text("")
    (root / "vite.config.js").write_text("export default {\n  base: '/my-repo/',\n}\n")
    plan = analyze_source(root)
    assert [f.id for f in plan.proposed_fixes] == ["vite-base-path"]
    ctx = await make_ctx(artifact_store, root, plan, {"fix_ids": ["vite-base-path"], "env": {}})
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Next)
    patched = await patched_tree(artifact_store, result, tmp_path)
    assert "base: '/'," in (patched / "vite.config.js").read_text()
    assert analyze_source(patched).proposed_fixes == []


async def test_env_values_are_not_copied_into_the_step_output(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    plan = AnalysisPlan(required_public_env_vars=["VITE_API_URL"])
    approval = {"fix_ids": [], "env": {"VITE_API_URL": "https://api.example.com"}}
    ctx = await make_ctx(artifact_store, project(tmp_path), plan, approval)
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Next) and result.output is not None
    assert result.output["env_var_names"] == ["VITE_API_URL"]
    assert "api.example.com" not in str(result.output)


# ---- bad approvals and bad patches -------------------------------------------------------------


async def test_unknown_fix_ids_are_rejected(artifact_store: ArtifactStore, tmp_path: Path) -> None:
    plan = AnalysisPlan(proposed_fixes=[fix("real", "a.txt", "one\ntwo\nthree\n", "x\n")])
    ctx = await make_ctx(artifact_store, project(tmp_path), plan, {"fix_ids": ["made-up"]})
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "invalid_approval"


async def test_env_vars_the_plan_never_asked_for_are_rejected(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    plan = AnalysisPlan(required_public_env_vars=["VITE_A"])
    ctx = await make_ctx(artifact_store, project(tmp_path), plan, {"env": {"VITE_B": "1"}})
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "invalid_approval"


async def test_private_env_names_in_an_approval_are_rejected(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    ctx = await make_ctx(
        artifact_store, project(tmp_path), AnalysisPlan(), {"env": {"DATABASE_URL": "postgres://x"}}
    )
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "invalid_approval"


async def test_a_patch_that_does_not_apply_fails_the_step_and_stores_nothing(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    root = project(tmp_path)
    stale = fix("stale", "a.txt", "completely\ndifferent\n", "text\n")  # does not match a.txt
    plan = AnalysisPlan(proposed_fixes=[stale])
    ctx = await make_ctx(artifact_store, root, plan, {"fix_ids": ["stale"]})
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "fix_failed"
    assert result.output == {"fix_id": "stale"} and "Change a.txt" in result.message
    assert not await artifact_store.exists(f"runs/{ctx.run.id}/apply_fixes/1/source.patched.tar.gz")


async def test_a_patch_trying_to_escape_the_project_fails(
    artifact_store: ArtifactStore, tmp_path: Path
) -> None:
    evil = Fix(
        id="evil",
        title="Evil",
        description="d",
        patch="--- /dev/null\n+++ b/../../escaped.txt\n@@ -0,0 +1 @@\n+pwned\n",
    )
    ctx = await make_ctx(
        artifact_store,
        project(tmp_path),
        AnalysisPlan(proposed_fixes=[evil]),
        {"fix_ids": ["evil"]},
    )
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Fail) and result.error_code == "fix_failed"
    assert not (tmp_path.parent / "escaped.txt").exists()


async def test_missing_source_fails_clearly(artifact_store: ArtifactStore, tmp_path: Path) -> None:
    ctx = await make_ctx(artifact_store, project(tmp_path), AnalysisPlan(), {}, with_clone=False)
    result = await step(artifact_store).run(ctx)
    assert isinstance(result, Fail)
