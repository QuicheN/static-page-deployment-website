"""Drive one deployment run through the running API, the way the frontend will.

Needs the API (`uvicorn app.main:app`) and a worker (`python -m app.worker_main`) running, and
a signed-in session: sign in once in your browser at http://localhost:8000/auth/github/login,
then copy the value of the `session` cookie for localhost from your browser's developer tools.

    export SESSION_COOKIE=<that value>
    export NETLIFY_TEST_TOKEN=<your Netlify test token>
    uv run python scripts/drive_run.py --repo OWNER/NAME --branch main --site-name my-test-site

The cookie and the token are only sent to the local API. Nothing goes public until you answer
"y" at the deploy prompt.
"""

import argparse
import os
import sys
import time

import httpx

API = os.environ.get("API_URL", "http://localhost:8000")
TERMINAL = {"DONE", "FAILED", "UNSUPPORTED", "CANCELLED"}


def fail(message: str) -> "None":
    print(f"\n{message}", file=sys.stderr)
    sys.exit(1)


def wait_for(client: httpx.Client, run_id: str, until: set[str]) -> dict:
    last = ""
    while True:
        run = client.get(f"/runs/{run_id}").raise_for_status().json()
        if run["status"] != last:
            print(f"  -> {run['status']}")
            last = run["status"]
        if run["status"] in until | TERMINAL:
            return run
        time.sleep(2)


def approve(client: httpx.Client, run: dict, gate: str, payload: dict) -> dict:
    r = client.post(
        f"/runs/{run['id']}/approvals/{gate}",
        json={"step_attempt": run["awaiting"]["step_attempt"], "payload": payload},
    )
    if r.status_code != 200:
        fail(f"The {gate} approval was refused: {r.text}")
    return r.json()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    parser.add_argument("--repo", required=True, help="owner/name of a public repository")
    parser.add_argument("--branch", default="main")
    parser.add_argument("--site-name", required=True, help="the Netlify site name to use")
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help="a public env var to set (repeatable)",
    )
    parser.add_argument("--fix", action="append", default=[], help="a proposed fix id to accept")
    args = parser.parse_args()

    cookie, token = os.environ.get("SESSION_COOKIE"), os.environ.get("NETLIFY_TEST_TOKEN")
    if not cookie or not token:
        fail("Set SESSION_COOKIE and NETLIFY_TEST_TOKEN first (see the top of this file).")

    with httpx.Client(base_url=API, cookies={"session": cookie}, timeout=60) as client:
        me = client.get("/me")
        if me.status_code != 200:
            fail("The session cookie was not accepted. Sign in again and copy a fresh one.")
        print(f"Signed in as {me.json()['github_login']}")

        r = client.post("/hosts/netlify/connect", json={"token": token})
        if r.status_code != 200:
            fail(f"Netlify did not accept the token: {r.text}")
        print(f"Netlify connected as {r.json()['account']}")

        r = client.post("/runs", json={"repo_full_name": args.repo, "branch": args.branch})
        if r.status_code != 201:
            fail(f"Could not start the run: {r.text}")
        run_id = r.json()["id"]
        print(f"Run {run_id} started")

        run = wait_for(client, run_id, {"AWAITING_PLAN_APPROVAL"})
        if run["status"] != "AWAITING_PLAN_APPROVAL":
            fail(f"Stopped at {run['status']}: {run.get('error_message')}")
        plan = next(s for s in run["steps"] if s["name"] == "analyze")["output"]["plan"]
        print(
            f"\nPlan: {plan['framework']}, build `{plan['build_command']}` -> {plan['output_dir']}"
        )
        for fix in plan["proposed_fixes"]:
            print(f"  fix {fix['id']}: {fix['title']}")
        env = dict(item.split("=", 1) for item in args.env)
        run = approve(client, run, "plan", {"fix_ids": args.fix, "env": env})

        run = wait_for(client, run_id, {"AWAITING_HOST"})
        if run["status"] != "AWAITING_HOST":
            fail(f"Stopped at {run['status']}: {run.get('error_message')}")
        shot = next(s for s in run["steps"] if s["name"] == "local_check")["output"]["report"]
        print(f"\nLocal check passed. Screenshot file: {shot['screenshot_key']}")
        hosts = client.get("/hosts", params={"run_id": run_id}).json()
        print(
            "Hosts:",
            ", ".join(f"{h['name']} ({'ok' if h['available'] else h['reason']})" for h in hosts),
        )
        run = approve(client, run, "host", {"host": "netlify"})

        print(f"\nReady to deploy to https://{args.site_name}.netlify.app")
        if input("Deploy now? This makes the site public. [y/N] ").strip().lower() != "y":
            client.post(f"/runs/{run_id}/cancel")
            fail("Cancelled. Nothing was uploaded.")
        run = approve(client, run, "deploy", {"host": "netlify", "site_name": args.site_name})

        run = wait_for(client, run_id, set())
        if run["status"] != "DONE":
            fail(f"Ended as {run['status']} ({run.get('error_code')}): {run.get('error_message')}")
        print(f"\nLive: {run['live_url']}")


if __name__ == "__main__":
    main()
