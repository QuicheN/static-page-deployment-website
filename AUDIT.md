# Progress audit against BUILD_PLAN.md

Audited on 2026-12-21, on branch `phase-5-analysis-build` (head `5a974d2`).

**Method:** I read the plan, then checked the repo: file tree, `pyproject.toml`, `ci.yml`, `docker-compose.yml`, DB models, routes, orchestrator code and git history. I counted the tests with `pytest --collect-only` and asked the GitHub API for CI runs. Nothing in this audit comes from memory of earlier sessions.

## Summary

| Phase | Status | Merged to `main` | Tag |
|---|---|---|---|
| 0 Repo and tooling | Done | Yes (initial commits) | |
| 1 Backend skeleton and Run DB | Done | Yes (PR #1) | |
| 2 Orchestrator | Done | Yes (PR #2, hardening in PR #3) | |
| 3 Artifact and secret stores | Done | Yes, together with Phase 4 (PR #4; no separate Phase 3 PR) | |
| 4 GitHub sign-in and clone | Done, with deviations | Yes (PR #4) | |
| 5 Analysis and build | Implemented and pushed | **No: no PR yet, no CI run yet** | |
| 6–16 | Not started | | `v0.1.0`, `v0.2.0`, `v0.3.0` not due yet |

Local quality gates at the last full run: ruff check and format clean, pyright 0 errors, **410 tests passed** (real Docker, SeaweedFS, npm registry). 410 tests are collected now, which matches.

The next gate is Phase 5's PR. The plan says to merge only after CI passes, and CI has not run on this branch (the GitHub API returned no runs). CI also runs the new Docker-based tests on a fresh runner for the first time, so it is the biggest unknown.

## Phase-by-phase

### Phase 0: Repo and tooling
- Met: layout matches section 5, `.env.example` has all 17 variables with blank values, `docker-compose.yml` has Postgres 17 and SeaweedFS with the `artifacts` bucket, CI has backend and frontend jobs, README has setup steps, `.env` is ignored.
- Deviation: CI also runs `ruff format --check`, starts SeaweedFS, and waits for the bucket. These go beyond the plan, and the extra checks are sensible.
- Gap: `models.yaml` at the repo root is in the layout but does not exist yet. It belongs to Phase 10.

### Phase 1: Backend skeleton and Run DB
- Met: settings, async DB, `/health`, structlog, CORS, all 8 tables with the required keys (unique `idempotency_key`, `ix_events_run_id_id`, `(repo, sha)` key on `analysis_cache`), Alembic migration and a migrations test.
- Deviation: a second migration adds `users.github_token_encrypted`. The plan's `users` table had no token column, but Phase 4 needs one.

### Phase 2: Orchestrator
- Met: states and allowed transitions, step registry with `Next`/`WaitFor`/`Retry`/`Fail`, `FOR UPDATE SKIP LOCKED` claims with leases and heartbeats, checkpoint, next job and events in one transaction, exponential backoff with a max attempt count, durable gates with stale-approval rejection, idempotency keys, and the fake-step tests the plan lists (crash and resume included).
- Deviation: `Fail` gained `output` and `artifact_keys` in Phase 5, so failed steps can keep their logs.
- Gaps:
  - **No worker entrypoint.** Nothing builds a `StepRegistry` with the real steps and calls `run_forever`. Only the tests do. No Phase asks for this explicitly, but a running system needs one. It is best done before Phase 8's end-to-end test.
  - The plan's `POST /runs/{id}/approvals/{gate}` HTTP route does not exist yet. The logic lives in `orchestrator/service.py` (`submit_approval`), and the route is in Phase 7's list.

### Phase 3: Artifact store and secret store
- Met: all six artifact methods, tar extraction hardened with `filter="data"`, a `SecretStore` interface with a Fernet implementation and a KMS stub, and a structlog redaction processor (by key name, pattern and known value). Tests run against SeaweedFS.
- Not checked in this audit: whether keys follow `runs/{run_id}/{step}/{attempt}/{name}` everywhere. The steps build their keys this way as far as I know, but I did not re-verify it.

### Phase 4: GitHub sign-in and the clone step
- Met: GitHub OAuth with a signed HTTP-only `SameSite=Lax` session cookie, the token encrypted at rest, the GitHub client with standard error types, the `SandboxProvider` interface, `LocalDockerProvider` (with a not-safe warning), `E2BProvider`, the clone step, `POST /runs`, and `respx` tests.
- Deviation: sign-in requests only `read:user`. Public repos only until Phase 13's GitHub App. This is a deliberate narrowing, noted in the README.
- Deviation: `LocalDockerProvider` cannot filter by hostname, so any policy other than "none" gives full internet. Documented in the README. Production needs E2B.
- **Risk: the E2B driver has only been tested against a fake SDK.** It has never run against the live service. The plan says to check E2B's docs for network controls, and I did, but live behavior is unverified.
- Gap: `GET /repos`, branches and the other `/runs` routes wait for Phase 7. Only `/auth/*`, `/me`, `POST /runs` and `/health` exist.
- Gap: the clone step does not strip symlinks, while the archive extractor refuses archives that contain links (`UnsafeArchiveError`). **A repo that contains a symlink would fail permanently.** This is safe, but it will reject real repos. It needs a decision: strip links at clone time, or accept the rejection.

### Phase 5: Deterministic analysis and the build step
- Met:
  - Analyzer: it detects the package manager, framework and build command and output folder, and flags backend needs as `UNSUPPORTED`.
  - `AnalysisPlan` and `Fix` models, with the cache keyed by repo and commit SHA.
  - Plan approval gate: its payload carries the fix IDs and env vars.
  - `apply_fixes`: applies only approved fixes, using a strict patcher.
  - `build`: install with the registry network only, then the network is cut for the build. Env vars reach only the build. Logs are redacted. Failure code `build_failed`.
  - Fixtures: `vite-app`, `plain-html`, `needs-backend` and `broken-build`, plus an end-to-end pipeline test.
- Deviation: new package `app/analysis/` (models, detector, patcher). The plan lists the logic under `steps/`. I did not ask before adding it, and I flagged it afterwards.
- Gap: the analysis step is deterministic only, as the plan says. Low-confidence results go nowhere until Phase 11.
- Gap: the plan says "apply fixes and build" retries up to 3 times with an agent. That belongs to Phase 11, so it is not a Phase 5 gap.
- Not done: the README does not describe the build step or the fixtures yet.
- **Open: no PR, no CI result.**

### Phases 6–16
Not started. Placeholders only:
- `app/checks/`, `app/agents/`, `app/llm/` and `app/integrations/hosts/` hold only `__init__.py`.
- `backend/prompts/*` holds `.gitkeep` files.
- `evals/results/` is empty.
- Frontend is the create-next-app scaffold plus shadcn config. No screens.
- Playwright is a dependency, but `uv run playwright install chromium` is only in the README.

## Dependency check (section 4)
- Backend runtime packages: all present in `pyproject.toml`. This includes ones that are not used yet (`openai`, `playwright`, `opentelemetry-*`, `sentry-sdk`, `sse-starlette`). Unused so far, so they only add install time.
- Backend dev packages: all present, including `testcontainers`.
- Frontend packages: scaffold only. I did not audit the dependency list against section 4, because the frontend work is Phase 9.
- Tooling: `gh` is not installed on this machine. The plan's Phase 0 says to use `gh repo create`. The user created the repo, so nothing was blocked.

## Process rules (section 6 and the user's standing instructions)
- One branch per phase and Conventional Commits: followed. Phase 5 has 8 commits.
- PRs merged after CI: followed for Phases 0–4. Phase 5 is pending.
- No secrets committed: `.env` is ignored and the repo has `.env.example` only. I did not run a secret scanner over history.
- No co-author trailer: verified. `git log --format=%B | grep -ci co-authored` returns 0 across all commits.
- The plan says one branch and PR per phase. Phase 3 had no branch or PR of its own; it was merged inside Phase 4's PR. The PR numbering is also off from the phases (PR #3 was the orchestrator hardening tests).
- Never delete failing tests: followed. Where a test was replaced (`test_plain_html_skips_symlinks`), it was replaced with two tests that cover the same behavior, and the reason is in the commit and summary.
- Accounts and keys: nothing was created by me. The user supplies OAuth apps and keys.

## Risks and open questions, in priority order
1. **Phase 5 CI is unverified.** The runner must build the sandbox image, run Docker containers and reach the npm registry from them. Open the PR and read the result before merging.
2. **No worker entrypoint** that wires the real steps into a registry and runs the loop. Needed before the Phase 8 end-to-end test.
3. **Symlinks in user repos** make the pipeline fail permanently (see Phase 4).
4. **E2B is untested against the live service**, and the local driver gives full internet for non-"none" policies. Fine for dev, not for strangers' repos.
5. **Docs lag:** README does not cover the build step or fixtures.
6. **Layout drift:** `app/analysis/` is not in the plan. Needs the user's sign-off or a move into `steps/`.

## Recommended next actions
1. User opens the Phase 5 PR, CI runs, then merge.
2. Decide on the symlink handling and the `app/analysis/` placement.
3. Update the README for Phase 5.
4. Start Phase 6 (headless checker) once Phase 5 is merged with green CI.
