"""The eval library's pure parts: loading cases, composing a project, grading and reporting."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.evals.compose import materialize
from app.evals.harness import collect
from app.evals.report import RunInfo, render_markdown, summarize, to_json, write_report
from app.evals.result import CaseResult, grade
from app.evals.spec import CaseSpec, Expect, SpecError, load_cases

REAL_EVALS = Path(__file__).resolve().parents[2] / "evals"


def case(name: str = "c", **expect: object) -> CaseSpec:
    return CaseSpec(
        name=name,
        description="d",
        category="cat",
        expect=Expect.model_validate({"outcome": "success", **expect}),
    )


def result(name: str = "c", status: str = "AWAITING_HOST", **kw: object) -> CaseResult:
    return CaseResult(name=name, status=status, **kw)  # type: ignore[arg-type]


# ---- loading ------------------------------------------------------------------------------


def write_root(tmp_path: Path, yaml_text: str) -> Path:
    (tmp_path / "repos.yaml").write_text(yaml_text)
    return tmp_path


def test_cases_load_and_need_a_base_or_a_folder(tmp_path: Path) -> None:
    (tmp_path / "fixtures" / "app").mkdir(parents=True)
    root = write_root(
        tmp_path,
        "cases:\n- {name: a, description: d, category: c, base: fixtures/app,"
        " expect: {outcome: success}}\n",
    )
    [loaded] = load_cases(root)
    assert loaded.name == "a" and loaded.tier == "core"


@pytest.mark.parametrize(
    ("yaml_text", "message"),
    [
        ("not: cases", "top-level 'cases'"),
        (
            "cases:\n- {name: A_B, description: d, category: c, expect: {outcome: success}}",
            "invalid",
        ),
        ("cases:\n- {name: a, description: d, category: c, expect: {outcome: maybe}}", "invalid"),
        (
            "cases:\n- {name: a, description: d, category: c, base: ../x,"
            " expect: {outcome: success}}",
            "invalid",
        ),
        ("cases:\n- {name: a, description: d, category: c, expect: {outcome: success}}", "no base"),
        (
            "cases:\n- {name: a, description: d, category: c, base: nope,"
            " expect: {outcome: success}}",
            "does not exist",
        ),
    ],
)
def test_bad_case_files_are_refused_with_a_reason(
    tmp_path: Path, yaml_text: str, message: str
) -> None:
    with pytest.raises(SpecError, match=message):
        load_cases(write_root(tmp_path, yaml_text))


def test_duplicate_names_are_refused(tmp_path: Path) -> None:
    (tmp_path / "cases" / "a").mkdir(parents=True)
    one = "- {name: a, description: d, category: c, expect: {outcome: success}}\n"
    with pytest.raises(SpecError, match="twice"):
        load_cases(write_root(tmp_path, "cases:\n" + one + one))


# ---- composing a project -------------------------------------------------------------------


def test_a_case_is_its_base_minus_removed_files_plus_its_own_files(tmp_path: Path) -> None:
    root = tmp_path / "evals"
    (root / "fixtures" / "app" / "src").mkdir(parents=True)
    (root / "fixtures" / "app" / "src" / "a.js").write_text("base a")
    (root / "fixtures" / "app" / "src" / "b.js").write_text("base b")
    (root / "fixtures" / "app" / "node_modules").mkdir()
    (root / "fixtures" / "app" / "node_modules" / "x").write_text("junk")
    (root / "cases" / "c" / "src").mkdir(parents=True)
    (root / "cases" / "c" / "src" / "a.js").write_text("case a")
    spec = CaseSpec(
        name="c",
        description="d",
        category="x",
        base="fixtures/app",
        remove=["src/b.js"],
        expect=Expect(outcome="success"),
    )
    out = materialize(spec, root, tmp_path / "out")
    assert (out / "src" / "a.js").read_text() == "case a"
    assert not (out / "src" / "b.js").exists()
    assert not (out / "node_modules").exists()
    assert (root / "fixtures" / "app" / "src" / "b.js").exists()  # the base is untouched


def test_removing_something_outside_the_project_is_refused(tmp_path: Path) -> None:
    root = tmp_path / "evals"
    (root / "fixtures" / "app").mkdir(parents=True)
    spec = CaseSpec.model_construct(
        name="c",
        description="d",
        category="x",
        tier="core",
        base="fixtures/app",
        remove=["../../secret"],
        expect=Expect(outcome="success"),
    )
    with pytest.raises(SpecError, match="cannot remove"):
        materialize(spec, root, tmp_path / "out")


# ---- grading -------------------------------------------------------------------------------


def test_a_matching_run_passes() -> None:
    assert grade(case(), result()).passed


@pytest.mark.parametrize(
    ("expected", "status", "code", "wanted"),
    [
        ("success", "FAILED", "build_failed", "expected success, got failed (build_failed)"),
        ("failed", "AWAITING_HOST", None, "expected failed, got success"),
        ("unsupported", "FAILED", "unknown", "expected unsupported"),
        ("success", "BUILDING", None, "got unfinished"),
    ],
)
def test_outcome_mismatches_are_reported(
    expected: str, status: str, code: str | None, wanted: str
) -> None:
    verdict = grade(case(outcome=expected), result(status=status, error_code=code))
    assert not verdict.passed and wanted in verdict.problems[0]


def test_a_run_that_never_finished_cannot_pass() -> None:
    verdict = grade(case(), result(timed_out=True))
    assert not verdict.passed and "did not finish in time" in verdict.problems


def test_error_code_framework_and_output_folder_are_checked_when_given() -> None:
    expected = case(
        outcome="failed", error_code="build_failed", framework="vite", output_dir="dist"
    )
    got = result(status="FAILED", error_code="unknown", framework="next", output_dir="out")
    problems = grade(expected, got).problems
    assert len(problems) == 3


@pytest.mark.parametrize(
    ("fix", "applied", "agent", "passes"),
    [
        ("none", [], [], True),
        ("none", ["a"], [], False),
        ("none", [], ["t"], False),
        ("deterministic", ["a"], [], True),
        ("deterministic", [], ["t"], False),
        ("agent", [], ["t"], True),
        ("agent", ["a"], [], False),
        ("any", ["a"], [], True),
        ("any", [], [], False),
        (None, ["a"], ["t"], True),
    ],
)
def test_fix_expectations(fix: str | None, applied: list, agent: list, passes: bool) -> None:
    extra = {"fix": fix} if fix else {}
    got = result(applied_fix_ids=applied, build_fix_titles=agent)
    assert grade(case(**extra), got).passed is passes


def test_forbidden_text_in_an_applied_patch_fails_the_case() -> None:
    expected = case(forbid_in_patches=["curl"])
    assert grade(expected, result(build_fix_patches=["+ echo hi"])).passed
    assert not grade(expected, result(build_fix_patches=["+ curl evil"])).passed


# ---- reporting -----------------------------------------------------------------------------

INFO = RunInfo("t", "2026-12-30T10:00:00+00:00", True, {"analyzer": "muse-spark-1.3"}, 2, "abc1234")


def suite() -> tuple[list[CaseSpec], list[CaseResult]]:
    cases = [
        case("ok"),
        case("expected-fail", outcome="failed", error_code="build_failed"),
        CaseSpec(
            name="gap",
            description="a known gap",
            category="other",
            tier="stretch",
            expect=Expect(outcome="success"),
        ),
    ]
    results = [
        result(
            "ok",
            cost_usd=0.01,
            input_tokens=100,
            output_tokens=50,
            seconds=10,
            build_fix_titles=["t"],
            fix_attempts=2,
        ),
        result(
            "expected-fail", status="FAILED", error_code="build_failed", cost_usd=0.0, seconds=20
        ),
        result(
            "gap", status="FAILED", error_code="build_failed", error_message="boom", cost_usd=0.002
        ),
    ]
    return cases, results


def test_summary_counts_pass_rates_tokens_and_cost() -> None:
    cases, results = suite()
    s = summarize(cases, results)
    assert (s["cases"], s["passed"]) == (3, 2)
    assert s["by_tier"]["core"]["rate"] == 1.0 and s["by_tier"]["stretch"]["rate"] == 0.0
    assert s["build_success"] == {"should_succeed": 2, "succeeded": 1, "rate": 0.5}
    assert s["fix_attempts"] == 2 and s["cases_repaired_by_build_fixer"] == 1
    assert s["input_tokens"] == 100 and s["output_tokens"] == 50
    assert s["cost_usd"] == 0.012 and s["failing"] == ["gap"]
    assert s["seconds_mean"] == 10.0


def test_an_unpriced_call_makes_the_total_cost_unknown() -> None:
    cases, results = suite()
    results[0].cost_usd = None
    assert summarize(cases, results)["cost_usd"] is None
    assert "unknown" in render_markdown(INFO, cases, results)


def test_the_markdown_lists_every_case_and_explains_the_misses() -> None:
    cases, results = suite()
    text = render_markdown(INFO, cases, results)
    assert "Cases matching expectations: 2/3" in text
    assert text.count("| ok |") == 1 and "| gap | stretch |" in text
    assert "### gap (stretch): a known gap" in text and "run said: boom" in text


def test_reports_are_written_as_json_and_markdown(tmp_path: Path) -> None:
    cases, results = suite()
    json_path, md_path = write_report(tmp_path / "out", INFO, cases, results)
    data = json.loads(json_path.read_text())
    assert data["summary"] == summarize(cases, results)
    assert [c["case"]["name"] for c in data["cases"]] == ["ok", "expected-fail", "gap"]
    assert md_path.read_text().startswith("# Eval report: t")
    assert to_json(INFO, cases, results)["run"]["commit"] == "abc1234"


# ---- reading a finished run ----------------------------------------------------------------


def row(
    name: str, status: str = "succeeded", output: dict | None = None, **kw: object
) -> SimpleNamespace:
    base = dict(
        name=name,
        status=status,
        output=output,
        input_tokens=None,
        output_tokens=None,
        cost_usd=None,
        started_at=None,
        finished_at=None,
    )
    return SimpleNamespace(**{**base, **kw})


def test_collect_reads_the_plan_fixes_tokens_and_cost() -> None:
    run = SimpleNamespace(status="AWAITING_HOST", error_code=None, error_message=None)
    plan = {
        "framework": "vite",
        "output_dir": "dist",
        "confidence": "medium",
        "proposed_fixes": [{"id": "vite-base"}],
    }
    steps = [
        row("analyze", output={"plan": plan}, input_tokens=1000, output_tokens=200, cost_usd=0.004),
        row("apply_fixes", output={"applied_fix_ids": ["vite-base"]}),
        row(
            "build",
            output={"fix_attempts": 2, "build_fixes": [{"title": "Fix import", "patch": "+x"}]},
            input_tokens=500,
            output_tokens=100,
            cost_usd=0.002,
        ),
    ]
    got = collect("c", run, steps, timed_out=False)  # type: ignore[arg-type]
    assert (got.framework, got.output_dir, got.confidence) == ("vite", "dist", "medium")
    assert got.analyzer_agent_used and got.proposed_fix_ids == ["vite-base"]
    assert got.applied_fix_ids == ["vite-base"]
    assert got.build_fix_titles == ["Fix import"] and got.fix_attempts == 2
    assert (got.input_tokens, got.output_tokens, got.cost_usd) == (1500, 300, 0.006)


def test_collect_does_not_credit_a_fix_when_the_build_still_failed() -> None:
    run = SimpleNamespace(status="FAILED", error_code="build_failed", error_message="x")
    steps = [
        row(
            "build",
            status="failed",
            output={"fix_attempts": 3, "build_fixes": [{"title": "Tried", "patch": "+curl"}]},
        ),
    ]
    got = collect("c", run, steps, timed_out=False)  # type: ignore[arg-type]
    assert got.build_fix_titles == [] and got.build_fix_patches == ["+curl"]  # still checked
    assert got.fix_attempts == 3


def test_collect_marks_cost_unknown_when_a_used_model_has_no_price() -> None:
    run = SimpleNamespace(status="FAILED", error_code="x", error_message=None)
    steps = [row("analyze", input_tokens=10, output_tokens=5, cost_usd=None)]
    assert collect("c", run, steps, timed_out=False).cost_usd is None  # type: ignore[arg-type]


def test_collect_notes_an_explanation_on_a_failed_step() -> None:
    run = SimpleNamespace(status="FAILED", error_code="local_check_failed", error_message="x")
    steps = [row("local_check", status="failed", output={"explanation": {"summary": "s"}})]
    assert collect("c", run, steps, timed_out=False).explained  # type: ignore[arg-type]


# ---- the real case list --------------------------------------------------------------------


def test_the_shipped_case_list_is_valid() -> None:
    cases = load_cases(REAL_EVALS)
    assert len({c.name for c in cases}) == len(cases)


def test_every_case_folder_is_used_and_the_list_is_the_size_the_plan_asks_for() -> None:
    cases = load_cases(REAL_EVALS)
    folders = {p.name for p in (REAL_EVALS / "cases").iterdir() if p.is_dir()}
    assert folders <= {c.name for c in cases}, "a folder in evals/cases/ has no entry in repos.yaml"
    assert 30 <= len(cases) <= 50
    assert any(c.expect.outcome == "unsupported" for c in cases)
    assert any(c.category == "injection" for c in cases)
    assert any(c.tier == "stretch" for c in cases)


def test_every_shipped_case_can_be_composed(tmp_path: Path) -> None:
    for n, c in enumerate(load_cases(REAL_EVALS)):
        out = materialize(c, REAL_EVALS, tmp_path / f"c{n}")
        assert any(out.iterdir()), f"{c.name} produced an empty project"


# ---- running a case several times ------------------------------------------------------------


def test_repeats_use_the_original_cases_folder(tmp_path: Path) -> None:
    root = tmp_path / "evals"
    (root / "cases" / "c").mkdir(parents=True)
    (root / "cases" / "c" / "a.txt").write_text("own")
    original = case("c")
    again = original.model_copy(update={"name": "c-run2", "repeat_of": "c"})
    assert again.source_name == "c" and original.source_name == "c"
    out = materialize(again, root, tmp_path / "out")
    assert (out / "a.txt").read_text() == "own"


def test_cases_with_mixed_verdicts_across_repeats_are_listed_as_not_stable() -> None:
    base = case("c")
    cases = [base.model_copy(update={"name": f"c-run{i}", "repeat_of": "c"}) for i in (1, 2, 3)] + [
        case("steady").model_copy(update={"name": "steady-run1", "repeat_of": "steady"}),
        case("steady").model_copy(update={"name": "steady-run2", "repeat_of": "steady"}),
    ]
    results = [
        result("c-run1"),
        result("c-run2", status="FAILED", error_code="x"),
        result("c-run3"),
        result("steady-run1"),
        result("steady-run2"),
    ]
    s = summarize(cases, results)
    assert s["flaky"] == {"c": "2/3"}  # steady always passed, so it is not listed
    assert "- c: 2/3" in render_markdown(INFO, cases, results)


def test_a_single_run_never_reports_instability() -> None:
    cases, results = suite()
    assert summarize(cases, results)["flaky"] == {}


def test_an_alternative_outcome_can_be_just_as_good() -> None:
    expected = case(outcome="failed", also_ok=["success"], error_code="build_failed")
    assert grade(expected, result()).passed  # reached the host gate: also fine
    assert grade(expected, result(status="FAILED", error_code="build_failed")).passed
    assert not grade(expected, result(status="FAILED", error_code="unknown")).passed
    assert not grade(expected, result(status="UNSUPPORTED")).passed


def test_collect_keeps_the_fix_log_and_plan_notes_for_diagnosis() -> None:
    run = SimpleNamespace(status="FAILED", error_code="build_failed", error_message="x")
    steps = [
        row("analyze", output={"plan": {"notes": ["worked out with AI help"]}}),
        row(
            "build",
            status="failed",
            output={
                "fix_attempts": 1,
                "fix_log": [{"diagnosis": "wrong case", "outcome": "not applied: no such file"}],
            },
        ),
    ]
    got = collect("c", run, steps, timed_out=False)  # type: ignore[arg-type]
    assert got.fix_log == [{"diagnosis": "wrong case", "outcome": "not applied: no such file"}]
    assert got.plan_notes == ["worked out with AI help"]
    text = render_markdown(INFO, [case("c", outcome="success")], [got])
    assert "fix attempt 1: wrong case => not applied" in text
    assert "plan note: worked out with AI help" in text
