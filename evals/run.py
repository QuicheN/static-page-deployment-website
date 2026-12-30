"""Run the eval suite and write a report to evals/results/.

From the backend folder (it needs Docker running for Postgres, the object store and sandboxes,
and MODEL_API_KEY in .env unless you pass --no-agents):

    uv run python ../evals/run.py --label baseline
    uv run python ../evals/run.py --label no-agents --no-agents
    uv run python ../evals/run.py --label try-ember --models /path/to/models.yaml
    uv run python ../evals/run.py --only vite-app --only tiny-bad-base
    uv run python ../evals/run.py --list

It uses a throwaway database and removes the artifacts it creates. It calls the real model, so a
full run costs a few cents. Results are comparable across runs only when the cases are the same.
"""

import argparse
import asyncio
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.evals.harness import HarnessConfig, run_cases
from app.evals.report import RunInfo, summarize, write_report
from app.evals.spec import SpecError, load_cases

EVALS = Path(__file__).resolve().parent


def git_commit() -> str | None:
    try:
        out = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=EVALS, capture_output=True, text=True, check=True
        )
        return out.stdout.strip() or None
    except (OSError, subprocess.CalledProcessError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--label", default=datetime.now(UTC).strftime("%Y%m%d-%H%M%S"))
    parser.add_argument(
        "--models", type=Path, help="a models.yaml to use instead of the shipped one"
    )
    parser.add_argument("--no-agents", action="store_true", help="deterministic code only")
    parser.add_argument("--only", action="append", default=[], metavar="CASE")
    parser.add_argument("--tier", choices=["core", "stretch"])
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        metavar="N",
        help="run every case N times (model answers vary; 3 gives a steadier picture)",
    )
    parser.add_argument("--jobs", type=int, default=3, help="runs processed at once (default 3)")
    parser.add_argument("--timeout", type=float, default=900, help="seconds allowed per run")
    parser.add_argument("--out", type=Path, default=EVALS / "results")
    parser.add_argument(
        "--fail-under", type=float, metavar="RATE", help="exit 1 below this pass rate"
    )
    parser.add_argument("--list", action="store_true", help="list the cases and exit")
    args = parser.parse_args()

    try:
        cases = load_cases(EVALS)
    except SpecError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.only:
        unknown = set(args.only) - {c.name for c in cases}
        if unknown:
            print(f"error: no such case: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 2
        cases = [c for c in cases if c.name in args.only]
    if args.tier:
        cases = [c for c in cases if c.tier == args.tier]
    if args.repeat > 1:
        cases = [
            c.model_copy(update={"name": f"{c.name}-run{i}", "repeat_of": c.name})
            for c in cases
            for i in range(1, args.repeat + 1)
        ]
    if args.list:
        for c in cases:
            print(f"{c.name:34} {c.tier:8} {c.category:18} expects {c.expect.outcome}")
        print(f"{len(cases)} cases")
        return 0

    configure_logging()
    settings = get_settings()
    config = HarnessConfig(
        evals_root=EVALS,
        jobs=args.jobs,
        run_timeout=args.timeout,
        models_path=args.models,
        agents=not args.no_agents,
    )
    started = datetime.now(UTC).isoformat(timespec="seconds")
    print(f"Running {len(cases)} cases, {config.jobs} at a time. This takes a while.")
    results, models = asyncio.run(run_cases(cases, config, settings))
    info = RunInfo(args.label, started, config.agents, models, config.jobs, git_commit())
    json_path, md_path = write_report(args.out, info, cases, results)
    summary = summarize(cases, results)
    print(f"\n{summary['passed']}/{summary['cases']} cases matched expectations")
    for name in summary["failing"]:
        print(f"  did not match: {name}")
    print(f"Report: {md_path}\n        {json_path}")
    if args.fail_under is not None and summary["pass_rate"] < args.fail_under:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
