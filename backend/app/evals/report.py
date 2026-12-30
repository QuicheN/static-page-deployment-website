"""Turn case results into numbers and a report people can read and diff."""

import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from app.evals.result import CaseResult, Verdict, grade, observed_outcome
from app.evals.spec import CaseSpec


@dataclass(frozen=True)
class RunInfo:
    label: str
    started_at: str  # ISO time
    agents: bool
    models: dict[str, str]  # role -> model used
    jobs: int
    commit: str | None = None


def _rate(passed: int, total: int) -> float:
    return round(passed / total, 4) if total else 0.0


def _flaky(cases: list[CaseSpec], verdicts: dict[str, Verdict]) -> dict[str, str]:
    """Cases that were run more than once and did not always get the same verdict: 'passed/runs'."""
    runs: dict[str, list[bool]] = defaultdict(list)
    for case in cases:
        runs[case.source_name].append(verdicts[case.name].passed)
    return {
        name: f"{sum(r)}/{len(r)}"
        for name, r in sorted(runs.items())
        if len(r) > 1 and len(set(r)) > 1
    }


def summarize(cases: list[CaseSpec], results: list[CaseResult]) -> dict[str, Any]:
    by_name = {r.name: r for r in results}
    verdicts: dict[str, Verdict] = {c.name: grade(c, by_name[c.name]) for c in cases}
    tiers: dict[str, list[bool]] = defaultdict(list)
    categories: dict[str, list[bool]] = defaultdict(list)
    for case in cases:
        tiers[case.tier].append(verdicts[case.name].passed)
        categories[case.category].append(verdicts[case.name].passed)

    should_succeed = [c for c in cases if c.expect.outcome == "success"]
    reached = [c for c in should_succeed if observed_outcome(by_name[c.name]) == "success"]
    costs = [by_name[c.name].cost_usd for c in cases]
    seconds = [by_name[c.name].seconds for c in cases]
    passed = sum(v.passed for v in verdicts.values())
    return {
        "cases": len(cases),
        "passed": passed,
        "pass_rate": _rate(passed, len(cases)),
        "by_tier": {
            k: {"cases": len(v), "passed": sum(v), "rate": _rate(sum(v), len(v))}
            for k, v in sorted(tiers.items())
        },
        "by_category": {
            k: {"cases": len(v), "passed": sum(v), "rate": _rate(sum(v), len(v))}
            for k, v in sorted(categories.items())
        },
        "build_success": {
            "should_succeed": len(should_succeed),
            "succeeded": len(reached),
            "rate": _rate(len(reached), len(should_succeed)),
        },
        "fix_attempts": sum(by_name[c.name].fix_attempts for c in cases),
        "cases_repaired_by_build_fixer": sum(bool(by_name[c.name].build_fix_titles) for c in cases),
        "cases_using_analyzer_agent": sum(by_name[c.name].analyzer_agent_used for c in cases),
        "input_tokens": sum(by_name[c.name].input_tokens for c in cases),
        "output_tokens": sum(by_name[c.name].output_tokens for c in cases),
        "cost_usd": None if any(c is None for c in costs) else round(sum(costs), 6),  # type: ignore[arg-type]
        "seconds_total": round(sum(seconds), 1),
        "seconds_mean": round(sum(seconds) / len(seconds), 1) if seconds else 0.0,
        "failing": [c.name for c in cases if not verdicts[c.name].passed],
        "flaky": _flaky(cases, verdicts),
    }


def to_json(info: RunInfo, cases: list[CaseSpec], results: list[CaseResult]) -> dict[str, Any]:
    by_name = {r.name: r for r in results}
    rows = []
    for case in cases:
        result = by_name[case.name]
        verdict = grade(case, result)
        rows.append(
            {
                "case": case.model_dump(mode="json"),
                "result": asdict(result),
                "passed": verdict.passed,
                "problems": verdict.problems,
            }
        )
    return {"run": asdict(info), "summary": summarize(cases, results), "cases": rows}


def _pct(rate: float) -> str:
    return f"{rate * 100:.0f}%"


def render_markdown(info: RunInfo, cases: list[CaseSpec], results: list[CaseResult]) -> str:
    s = summarize(cases, results)
    by_name = {r.name: r for r in results}
    cost = "unknown (a model has no price)" if s["cost_usd"] is None else f"${s['cost_usd']:.4f}"
    lines = [
        f"# Eval report: {info.label}",
        "",
        f"- Started: {info.started_at}" + (f" (commit {info.commit[:7]})" if info.commit else ""),
        f"- Agents: {'on' if info.agents else 'off (deterministic code only)'}",
        "- Models: " + (", ".join(f"{r}={m}" for r, m in sorted(info.models.items())) or "none"),
        "",
        "## Summary",
        "",
        f"- **Cases matching expectations: {s['passed']}/{s['cases']} ({_pct(s['pass_rate'])})**",
        f"- Should-succeed cases that got through build and browser check: "
        f"{s['build_success']['succeeded']}/{s['build_success']['should_succeed']} "
        f"({_pct(s['build_success']['rate'])})",
        f"- Build fixer: {s['fix_attempts']} attempts, "
        f"{s['cases_repaired_by_build_fixer']} cases repaired. "
        f"Analyzer agent used in {s['cases_using_analyzer_agent']} cases.",
        f"- Tokens: {s['input_tokens']:,} in, {s['output_tokens']:,} out. Cost: {cost}",
        f"- Time: {s['seconds_total']}s of step time in total, {s['seconds_mean']}s per case",
        "",
        "| Group | Passed | Rate |",
        "| --- | --- | --- |",
    ]
    for tier, v in s["by_tier"].items():
        lines.append(f"| tier: {tier} | {v['passed']}/{v['cases']} | {_pct(v['rate'])} |")
    for cat, v in s["by_category"].items():
        lines.append(f"| {cat} | {v['passed']}/{v['cases']} | {_pct(v['rate'])} |")

    lines += [
        "",
        "## Cases",
        "",
        "| Case | Tier | Expected | Got | OK | Fixes | Tokens | Cost | Time |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for case in cases:
        r = by_name[case.name]
        v = grade(case, r)
        got = observed_outcome(r) + (f" ({r.error_code})" if r.error_code else "")
        fixes = f"{len(r.applied_fix_ids)} built-in, {len(r.build_fix_titles)} agent"
        cost = "?" if r.cost_usd is None else f"${r.cost_usd:.4f}"
        lines.append(
            f"| {case.name} | {case.tier} | {case.expect.outcome} | {got} | "
            f"{'yes' if v.passed else '**NO**'} | {fixes} | "
            f"{r.input_tokens + r.output_tokens:,} | {cost} | {r.seconds:.0f}s |"
        )

    if s["flaky"]:
        lines += ["", "## Not stable between runs (passed/runs)", ""]
        lines += [f"- {name}: {score}" for name, score in s["flaky"].items()]

    misses = [(c, grade(c, by_name[c.name])) for c in cases if not grade(c, by_name[c.name]).passed]
    if misses:
        lines += ["", "## Where it did not match", ""]
        for case, verdict in misses:
            r = by_name[case.name]
            lines.append(f"### {case.name} ({case.tier}): {case.description}")
            lines += [f"- {p}" for p in verdict.problems]
            if r.error_message:
                lines.append(f"- run said: {r.error_message[:300]}")
            lines += [
                f"- fix attempt {n}: {a['diagnosis'][:160]} => {a['outcome'][:160]}"
                for n, a in enumerate(r.fix_log, 1)
            ]
            if r.fixer_error:
                lines.append(f"- the build fixer could not run: {r.fixer_error}")
            lines += [f"- plan note: {note[:200]}" for note in r.plan_notes]
            lines.append("")
    return "\n".join(lines) + "\n"


def write_report(
    out_dir: Path, info: RunInfo, cases: list[CaseSpec], results: list[CaseResult]
) -> tuple[Path, Path]:
    """Write `<label>.json` and `<label>.md` into `out_dir`."""
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / f"{info.label}.json"
    md_path = out_dir / f"{info.label}.md"
    json_path.write_text(json.dumps(to_json(info, cases, results), indent=2, sort_keys=True) + "\n")
    md_path.write_text(render_markdown(info, cases, results))
    return json_path, md_path
