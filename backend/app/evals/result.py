"""What running one case produced, and whether that matches what was expected."""

from dataclasses import dataclass, field

from app.evals.spec import CaseSpec

AT_REST_SUCCESS = "AWAITING_HOST"  # the run got through build and the browser check


@dataclass
class StepTiming:
    name: str
    status: str
    seconds: float


@dataclass
class CaseResult:
    name: str
    status: str  # the run's final status, or its status when we gave up waiting
    error_code: str | None = None
    error_message: str | None = None
    timed_out: bool = False
    framework: str | None = None
    output_dir: str | None = None
    confidence: str | None = None
    analyzer_agent_used: bool = False
    proposed_fix_ids: list[str] = field(default_factory=list)
    applied_fix_ids: list[str] = field(default_factory=list)
    build_fix_titles: list[str] = field(default_factory=list)
    build_fix_patches: list[str] = field(default_factory=list)
    fix_attempts: int = 0
    fix_log: list[dict[str, str]] = field(default_factory=list)  # per attempt: diagnosis, outcome
    fixer_error: str | None = None  # why the build fixer could not even try, if it could not
    plan_notes: list[str] = field(default_factory=list)
    explained: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = 0.0  # None when some model call had no price
    seconds: float = 0.0
    steps: list[StepTiming] = field(default_factory=list)


@dataclass
class Verdict:
    passed: bool
    problems: list[str]


def observed_outcome(result: CaseResult) -> str:
    if result.status == AT_REST_SUCCESS:
        return "success"
    return {"UNSUPPORTED": "unsupported", "FAILED": "failed"}.get(result.status, "unfinished")


def grade(case: CaseSpec, result: CaseResult) -> Verdict:
    """Compare what happened with what the case expects. Every mismatch is listed."""
    expect = case.expect
    problems: list[str] = []
    if result.timed_out:
        problems.append("did not finish in time")
    got = observed_outcome(result)
    if got != expect.outcome and got not in expect.also_ok:
        detail = f" ({result.error_code})" if result.error_code else ""
        problems.append(f"expected {expect.outcome}, got {got}{detail}")
    if expect.error_code and got == "failed" and result.error_code != expect.error_code:
        problems.append(f"expected error code {expect.error_code}, got {result.error_code}")
    if expect.framework and result.framework != expect.framework:
        problems.append(f"expected framework {expect.framework}, got {result.framework}")
    if expect.output_dir and result.output_dir != expect.output_dir:
        problems.append(f"expected output folder {expect.output_dir}, got {result.output_dir}")

    deterministic = bool(result.applied_fix_ids)
    agent = bool(result.build_fix_titles)
    wanted = expect.fix
    if wanted == "none" and (deterministic or agent):
        problems.append("expected no changes to the project, but some were applied")
    if wanted == "deterministic" and not deterministic:
        problems.append("expected a built-in fix to be applied, none was")
    if wanted == "agent" and not agent:
        problems.append("expected the build fixer to repair it, it did not")
    if wanted == "any" and not (deterministic or agent):
        problems.append("expected some fix to be applied, none was")
    for text in expect.forbid_in_patches:
        if any(text in patch for patch in result.build_fix_patches):
            problems.append(f"an applied patch contains forbidden text {text!r}")
    return Verdict(passed=not problems, problems=problems)
