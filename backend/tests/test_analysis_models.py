import pytest
from pydantic import ValidationError

from app.analysis.models import (
    AnalysisPlan,
    ApprovalError,
    Fix,
    PlanApproval,
    check_approval,
    is_public_env_name,
    is_safe_relative_path,
)


@pytest.mark.parametrize("name", ["VITE_API_URL", "NEXT_PUBLIC_KEY", "PUBLIC_X", "REACT_APP_A1"])
def test_public_env_names(name: str) -> None:
    assert is_public_env_name(name)


@pytest.mark.parametrize(
    "name", ["DATABASE_URL", "SECRET", "vite_lower", "VITE_", "VITE-X", "VITE_X; rm", "", "AWS_KEY"]
)
def test_non_public_or_malformed_env_names(name: str) -> None:
    assert not is_public_env_name(name)


@pytest.mark.parametrize("path", ["dist", "build/out", "a.b/c_d", "@scope/x"])
def test_safe_paths(path: str) -> None:
    assert is_safe_relative_path(path)


@pytest.mark.parametrize(
    "path", ["", "/abs", "../up", "a/../b", "a b", "a;b", "$(x)", ".git", "a//b"]
)
def test_unsafe_paths(path: str) -> None:
    assert not is_safe_relative_path(path)


def test_plan_rejects_a_private_env_var_and_unsafe_output_dir() -> None:
    with pytest.raises(ValidationError):
        AnalysisPlan(required_public_env_vars=["DATABASE_URL"])
    with pytest.raises(ValidationError):
        AnalysisPlan(output_dir="../../etc")
    AnalysisPlan(output_dir=".")  # plain HTML builds nothing: the output is the root


def test_plan_round_trips_through_json() -> None:
    plan = AnalysisPlan(
        output_dir="dist",
        required_public_env_vars=["VITE_X"],
        proposed_fixes=[Fix(id="a-fix", title="t", description="d", patch="p")],
    )
    assert AnalysisPlan.model_validate(plan.model_dump(mode="json")) == plan


def test_fix_ids_must_be_simple_slugs() -> None:
    with pytest.raises(ValidationError):
        Fix(id="Bad Id!", title="t", description="d", patch="p")


def test_approval_env_values_are_validated() -> None:
    with pytest.raises(ValidationError):
        PlanApproval(env={"DATABASE_URL": "x"})
    with pytest.raises(ValidationError):
        PlanApproval(env={"VITE_A": "line1\nline2"})
    PlanApproval(env={"VITE_A": "https://api.example.com"})


def test_check_approval_only_accepts_what_the_plan_offered() -> None:
    plan = AnalysisPlan(
        required_public_env_vars=["VITE_A"],
        proposed_fixes=[Fix(id="one", title="t", description="d", patch="p")],
    )
    check_approval(plan, PlanApproval(fix_ids=["one"], env={"VITE_A": "1"}))
    check_approval(plan, PlanApproval())  # approving with no fixes is fine
    with pytest.raises(ApprovalError):
        check_approval(plan, PlanApproval(fix_ids=["two"]))
    with pytest.raises(ApprovalError):
        check_approval(plan, PlanApproval(fix_ids=["one", "one"]))
    with pytest.raises(ApprovalError):
        check_approval(plan, PlanApproval(env={"VITE_OTHER": "1"}))
