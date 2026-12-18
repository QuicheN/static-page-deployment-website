# Build plan: AI deployment assistant for static sites

This is the implementation plan for a tool that takes a static website from a GitHub repo to a live public URL on the user's own hosting account. Specialized AI agents find and fix the problems, deterministic code checks the result, and the user approves the key decisions.

**How to use this plan (for Claude Code):** work through the phases in order. Each phase lists what to build, which technologies to use, what "done" means, and when to commit. Don't start a phase until the previous phase's tests pass. When a step depends on an outside API (GitHub, Netlify, Meta Model API, E2B), check that service's current documentation before writing the code; don't rely on memory. Ask before making architecture changes that differ from this plan.

---

## 1. Code flow (what one deployment run does)

| # | Step | Run by | What happens |
|---|---|---|---|
| 1 | Get the GitHub link | Code | User signs in with GitHub (read access) and picks a repo and branch. A sandbox clones it at a pinned commit SHA. The snapshot is saved to object storage. |
| 2 | Analyze | Plain code first, agent as fallback | Detect the framework, build command and output folder. List the fixes needed. If the app needs a backend, stop with a clear message. Cache the result by commit SHA. |
| 3 | Confirm the plan | User gate | Show the proposed fixes and settings in plain language. The user approves and fills in any public env vars. |
| 4 | Apply fixes and build | Code + agent | Apply the approved fixes and build in a sandbox. If the build fails, the Build fixer agent reads the error and proposes a patch, and the build retries (max 3 attempts). |
| 5 | Check locally | Code | Serve the build, open it in headless Chromium, check rendering, console errors and a basic interaction, and take a screenshot. |
| 6 | Pick a host and connect | User gate | Hosts that can't run this site are greyed out. The user connects their account, and the token is checked right away. |
| 7 | Approve the deploy | User gate | Show the screenshot and the site name/URL. Nothing goes public until the user clicks Deploy. |
| 8 | Deploy and check live | Code (agent only on failure) | Upload as a preview, run the same checks on the preview URL, then promote to live. If a check fails, the previous version stays live and the Failure explainer agent explains what went wrong. |
| 9 | Hand back | Code | Give the user the live URL and open a pull request with the fixes and host config. |

### Orchestrator states

```
CREATED → CLONING → ANALYZING → AWAITING_PLAN_APPROVAL → APPLYING_FIXES → BUILDING
→ LOCAL_CHECK → AWAITING_HOST → AWAITING_DEPLOY_APPROVAL → DEPLOYING_PREVIEW
→ LIVE_CHECK → PROMOTING → OPENING_PR → DONE

Terminal states: DONE, FAILED, UNSUPPORTED (needs a backend), CANCELLED
```

---

## 2. Architecture rules (apply to every phase)

1. **The orchestrator is the only thing with authority.** Agents return proposals in a fixed Pydantic schema. Deterministic code applies them. Agents never call GitHub, a host or the secrets store directly.
2. **Every step is a checkpoint.** A step's inputs, output and artifact links are written to the `steps` table when it finishes. A crashed worker resumes from the last completed step.
3. **Approval gates are durable waits.** A run in an `AWAITING_*` state can wait indefinitely; no worker is held.
4. **Side effects are idempotent.** Deploys, promotions and PRs carry the run ID as an idempotency key. A retry must never deploy twice or open two PRs.
5. **User code is untrusted.** It runs only in a disposable sandbox with no secrets, capped CPU/memory/time, and network access limited to package registries during install.
6. **Integrations are deterministic code, not agents.** They return consistent error types (`auth_expired`, `rate_limited`, `quota_exceeded`, `invalid_config`, `unknown`).
7. **Model choice lives in config.** Agents call one LLM gateway by role name. No agent imports a provider SDK.
8. **Secrets never reach the browser, the sandbox or the logs.**

---

## 3. Tech stack

| Layer | Technology |
|---|---|
| Frontend | Next.js (App Router), React, TypeScript, Tailwind CSS, shadcn/ui, TanStack Query |
| API client | Generated from FastAPI's OpenAPI schema with `openapi-typescript` + `openapi-fetch` |
| Live updates | Server-Sent Events (`sse-starlette`) |
| Backend | Python 3.12+, FastAPI, Pydantic v2, `pydantic-settings` |
| Auth | GitHub OAuth handled by FastAPI (Authlib), HTTP-only session cookie. This keeps GitHub tokens in the backend, where cloning and PRs need them. The Next.js app only redirects to the backend's login route. |
| Database | Postgres 17 (Docker locally, Neon in production), SQLAlchemy 2.0 (async), `asyncpg`, Alembic |
| Orchestrator | Postgres-backed job loop using `SELECT … FOR UPDATE SKIP LOCKED`, behind an interface so Temporal can replace it later |
| Object storage | SeaweedFS locally (MinIO's images are no longer on Docker Hub), Cloudflare R2 in production, via `boto3` (S3 API) |
| Secrets | Envelope encryption with `cryptography` (Fernet) locally; a KMS key or secrets manager in production, behind a `SecretStore` interface |
| Sandboxes | `SandboxProvider` interface with two drivers: `LocalDockerProvider` (dev only, own test repos) and `E2BProvider` (anything else) |
| Browser checks | Playwright (Python) with Chromium |
| LLM | Meta Model API (OpenAI-compatible) through the `openai` SDK: `muse-spark-1.3` for Analyzer and Build fixer, `muse-ember-1.0` for Failure explainer and classifiers |
| Host adapters | `httpx` clients. Netlify first, then Cloudflare Pages, Vercel, GitHub Pages |
| Quality | Ruff, Pyright, pytest, pytest-asyncio; ESLint, Prettier, `tsc --noEmit` |
| Observability | OpenTelemetry (traces tagged with run ID), Sentry |
| CI | GitHub Actions |
| Production hosting of the tool | Frontend on Vercel; API and workers as containers on Fly.io; Neon; R2; E2B |

---

## 4. Dependencies

### System tools (install on the dev machine)
- Git and GitHub CLI (`gh`)
- Node.js (current LTS) via `fnm` or `nvm`, and pnpm (`corepack enable`)
- Python 3.12+ and `uv`
- Docker Desktop or OrbStack
- Playwright Chromium (`uv run playwright install chromium`)

### Backend Python packages (`uv add`)
- Runtime: `fastapi`, `uvicorn[standard]`, `pydantic`, `pydantic-settings`, `sqlalchemy[asyncio]`, `asyncpg`, `alembic`, `httpx`, `sse-starlette`, `authlib`, `itsdangerous`, `boto3`, `cryptography`, `openai`, `e2b`, `docker`, `playwright`, `pyyaml`, `structlog`, `opentelemetry-sdk`, `opentelemetry-instrumentation-fastapi`, `sentry-sdk`
- Dev: `ruff`, `pyright`, `pytest`, `pytest-asyncio`, `respx` (mock httpx), `testcontainers[postgres]`

### Frontend packages (`pnpm add`)
- Runtime: `next`, `react`, `react-dom`, `@tanstack/react-query`, `openapi-fetch`, `tailwindcss`, shadcn/ui components, `lucide-react`, `zod`
- Dev: `typescript`, `openapi-typescript`, `eslint`, `eslint-config-next`, `prettier`

### Accounts and keys (the user creates these; Claude Code must not)
- GitHub OAuth App (callback `http://localhost:8000/auth/github/callback`), later a GitHub App for PRs
- Meta Model API key
- E2B API key
- Netlify personal access token (test account)
- Later: Neon, Cloudflare R2, Fly.io, Vercel, Sentry

---

## 5. Repo layout

```
/
├── backend/
│   ├── app/
│   │   ├── api/            # FastAPI routers (auth, runs, approvals, hosts, events)
│   │   ├── core/           # config, logging, security, db session
│   │   ├── db/             # SQLAlchemy models, Alembic migrations
│   │   ├── orchestrator/   # state machine, step registry, worker loop
│   │   ├── steps/          # one module per step (clone, analyze, build, ...)
│   │   ├── agents/         # analyzer, build_fixer, failure_explainer + schemas
│   │   ├── llm/            # gateway, provider adapters, models.yaml loader
│   │   ├── sandbox/        # SandboxProvider, LocalDockerProvider, E2BProvider
│   │   ├── integrations/   # github/, hosts/ (base.py, netlify.py, ...)
│   │   ├── storage/        # artifact store, secret store
│   │   └── checks/         # Playwright checker
│   ├── prompts/            # analyzer/v1.md, build_fixer/v1.md, ...
│   ├── tests/
│   └── pyproject.toml
├── frontend/               # Next.js app
├── evals/                  # eval runner + list of test repos and expected outcomes
├── models.yaml
├── docker-compose.yml
├── .env.example
├── .github/workflows/ci.yml
└── README.md
```

---

## 6. Git and commit rules

- Create the GitHub repo in Phase 0 and push `main` before writing app code.
- Work on one branch per phase (`phase-1-backend-skeleton`, …). Open a PR and merge to `main` at the end of each phase, after CI passes.
- Commit at every **Commit** marker below, and only when tests and linters pass. Use Conventional Commits (`feat:`, `fix:`, `chore:`, `test:`, `docs:`).
- Never commit `.env`, keys, tokens or real user data. `.env` must be in `.gitignore` from the first commit; commit `.env.example` with blank values.
- Tag milestones: `v0.1.0` after Phase 8 (first end-to-end deploy without agents), `v0.2.0` after Phase 12 (agents), `v0.3.0` after Phase 15 (production).

---

## 7. Implementation phases

### Phase 0: Repo and tooling

1. Create the repo layout above. Initialize Git and a `.gitignore` covering Python, Node, `.env`, `.venv`, `node_modules`, build output and Playwright artifacts.
2. Write `docker-compose.yml` with Postgres 17 and SeaweedFS (`weed mini`, S3 API on port 8333, creating an `artifacts` bucket on startup).
3. Write `.env.example` with every variable used in this plan, values blank:
   `DATABASE_URL, S3_ENDPOINT, S3_ACCESS_KEY, S3_SECRET_KEY, S3_BUCKET, SECRET_ENCRYPTION_KEY, SESSION_SECRET, GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, FRONTEND_URL, BACKEND_URL, MODEL_API_KEY, MODEL_API_BASE_URL, E2B_API_KEY, SANDBOX_PROVIDER, NETLIFY_TEST_TOKEN, SENTRY_DSN`
4. Scaffold `backend/` with `uv init`, add Ruff and Pyright config, and a placeholder test.
5. Scaffold `frontend/` with `create-next-app` (TypeScript, Tailwind, App Router, ESLint), then initialize shadcn/ui.
6. Add `.github/workflows/ci.yml`: backend job (uv sync, ruff, pyright, pytest with a Postgres service) and frontend job (pnpm install, lint, typecheck, build).
7. Write a `README.md` with setup steps.

**Done when:** `docker compose up -d` starts Postgres and SeaweedFS, both projects install, CI passes on GitHub.
**Commit:** `chore: scaffold monorepo, docker compose and CI`. Create the GitHub repo with `gh repo create` and push `main`.

---

### Phase 1: Backend skeleton and Run DB

1. `core/config.py`: settings via `pydantic-settings`, loaded from `.env`.
2. `core/db.py`: async SQLAlchemy engine and session dependency.
3. FastAPI app with `/health` (checks DB and object store), structured logging with `structlog`, CORS for `FRONTEND_URL`.
4. SQLAlchemy models and the first Alembic migration:
   - `users`: id, github_id, github_login, created_at
   - `runs`: id (UUID), user_id, repo_full_name, branch, commit_sha, status, current_step, host, site_name, live_url, error_code, error_message, created_at, updated_at
   - `steps`: id, run_id, name, attempt, status (`pending`/`running`/`succeeded`/`failed`), input (JSONB), output (JSONB), artifact_keys (JSONB), model, prompt_version, input_tokens, output_tokens, cost_usd, idempotency_key (unique), started_at, finished_at, heartbeat_at, worker_id
   - `events`: id (bigserial), run_id, ts, type, message, data (JSONB). Index on `(run_id, id)`.
   - `approvals`: id, run_id, gate (`plan`/`host`/`deploy`), step_attempt, payload (JSONB), approved_by, approved_at
   - `host_connections`: id, user_id, host, encrypted_token, token_hint (last 4 chars), validated_at, created_at
   - `jobs`: id, run_id, step_name, status, available_at, locked_by, locked_until, attempts
   - `analysis_cache`: repo_full_name, commit_sha, result (JSONB), created_at. Primary key on (repo, sha).
5. Tests: migrations apply cleanly on a fresh database (use `testcontainers` or the CI Postgres service).

**Done when:** `alembic upgrade head` works, `/health` returns OK, tests pass.
**Commit:** `feat(backend): app skeleton, settings and run database schema`.

---

### Phase 2: Orchestrator

1. `orchestrator/states.py`: the state enum and allowed transitions from section 1. Reject invalid transitions.
2. `orchestrator/registry.py`: a `Step` protocol (`name`, `async run(ctx) -> StepResult`) and a registry mapping states to steps. `StepResult` is either `next_state + output`, `wait_for(gate)`, `retry(after_seconds)` or `fail(error_code, message)`.
3. `orchestrator/worker.py`: a loop that claims jobs with `SELECT … FOR UPDATE SKIP LOCKED`, sets `locked_until`, runs the step, writes the checkpoint and the next job **in one transaction**, and emits events. Heartbeats extend `locked_until`; an expired lock makes the job claimable again.
4. Retries with exponential backoff and a max attempt count per step.
5. Approval gates: entering an `AWAITING_*` state writes no job. `POST /runs/{id}/approvals/{gate}` validates that the run is in that gate state and the payload matches the current step attempt, stores the approval, and enqueues the next step.
6. `orchestrator/events.py`: helper to append events. Every state change and every step start/finish emits one.
7. Idempotency: helper that derives `idempotency_key = f"{run_id}:{step}:{attempt}"` and checks for an existing successful step before running side effects.
8. Tests with fake steps: happy path, retry then succeed, crash mid-step (lock expires, another worker resumes), approval wait, stale approval rejected, duplicate side effect prevented.

**Done when:** a fake run moves through every state using fake steps, and the crash/resume test passes.
**Commit:** `feat(orchestrator): durable step state machine with checkpoints, retries and approval gates`.

---

### Phase 3: Artifact store and secret store

1. `storage/artifacts.py`: `put_bytes`, `put_file`, `put_dir_as_tar`, `get`, `presigned_get_url`, `presigned_put_url`. Keys follow `runs/{run_id}/{step}/{attempt}/{name}`.
2. `storage/secrets.py`: `SecretStore` interface with `encrypt(plaintext) -> ciphertext` and `decrypt`. Local implementation uses Fernet with `SECRET_ENCRYPTION_KEY`. Leave a stub for a KMS-backed implementation.
3. Make sure no secret appears in logs: add a `structlog` processor that redacts known secret fields.
4. Tests: round-trip artifacts against SeaweedFS; encrypt/decrypt; redaction.

**Commit:** `feat(storage): artifact store and encrypted secret store`.

---

### Phase 4: GitHub sign-in and the clone step

1. `api/auth.py`: GitHub OAuth with Authlib. Routes `/auth/github/login`, `/auth/github/callback`, `/auth/logout`, `/me`. Request read-only scopes. Store the GitHub token encrypted via `SecretStore`; the session cookie holds only the user ID, signed with `SESSION_SECRET`, HTTP-only, `SameSite=Lax`.
2. `integrations/github/client.py`: list repos, list branches, resolve a branch to a commit SHA, create a short-lived authenticated clone URL. Map errors to the standard error types.
3. `sandbox/base.py`: `SandboxProvider` protocol with `create(limits) -> Sandbox`, and `Sandbox` with `exec(cmd, timeout, env)`, `upload`, `download_dir`, `set_network(policy)`, `destroy`. `limits` covers CPU, memory, disk and wall-clock timeout.
4. `sandbox/local_docker.py`: dev-only driver using the Docker SDK (`--network none` by default, resource limits, auto-remove). Log a clear warning that it is not safe for untrusted repos.
5. `sandbox/e2b.py`: driver for E2B using its Python SDK. Check E2B's current docs for network controls and templates.
6. `steps/clone.py`: resolve the SHA, clone at that SHA inside a sandbox (`git clone --filter=blob:none`, then `git checkout <sha>`), tar the source and upload it to the artifact store. The GitHub token is used to fetch outside the build sandbox or through a short-lived URL, never passed in as a persistent env var.
7. `POST /runs` (repo, branch) creates a run and enqueues the clone step.
8. Tests: GitHub client with `respx` mocks; clone step against a public test repo with the local Docker driver.

**Commit:** `feat: GitHub sign-in, sandbox providers and clone-at-commit step`.

---

### Phase 5: Deterministic analysis and the build step

1. `steps/analyze.py` (no AI yet): read `package.json`, lockfiles and config files to detect package manager (npm/pnpm/yarn), framework (Vite, Next.js static export, Astro, Create React App, plain HTML), build command and output folder. Detect backend needs (API routes, server-only Next.js features, server frameworks in dependencies, `.env` references to private secrets) and set the run to `UNSUPPORTED` with a plain-language reason.
2. Output an `AnalysisPlan` Pydantic model: framework, package_manager, install_command, build_command, output_dir, required_public_env_vars, proposed_fixes (list of `Fix` with id, description, file patch), confidence, unsupported_reason. Store it in `analysis_cache` keyed by commit SHA.
3. Plan approval gate: the approval payload contains the accepted fix IDs and public env var values.
4. `steps/apply_fixes.py`: apply only the approved fixes as patches to the source tarball, store the patched tarball and the diff.
5. `steps/build.py`: in a fresh sandbox, run install with network access only to package registries, then cut network and run the build with the approved env vars. Capture exit code, last N KB of stdout/stderr, and the output folder. Upload logs and output. Fail with `build_failed` and the logs if it doesn't build (agents come in Phase 11).
6. Tests with fixture repos in `evals/fixtures/`: a working Vite app, a plain HTML site, a repo that needs a backend, a repo with a broken build.

**Commit:** `feat: deterministic analysis, plan approval gate and sandboxed build step`.

---

### Phase 6: Headless checker

1. `checks/browser.py`: serve the build output with a simple static server in the sandbox (or from a local temp dir for the local driver), then open it with Playwright Chromium.
2. Checks: page loads with HTTP 200, non-empty `<body>`, no uncaught exceptions, console errors collected, broken asset requests (404s) collected, one basic interaction (click the first link or button and confirm the page doesn't crash), full-page screenshot.
3. Return a `CheckReport` model (passed, errors, warnings, failed_requests, screenshot_key). Make the checker take a URL so the same code runs against the preview URL in Phase 8.
4. `steps/local_check.py`: run the checker and store the report and screenshot.
5. Tests: passing fixture, fixture with a console error, fixture with a broken asset path.

**Commit:** `feat(checks): Playwright checker with screenshot and report`.

---

### Phase 7: API endpoints and live events

1. Routers: `GET /repos`, `GET /repos/{owner}/{repo}/branches`, `POST /runs`, `GET /runs`, `GET /runs/{id}`, `POST /runs/{id}/approvals/{gate}`, `POST /runs/{id}/cancel`, `GET /runs/{id}/artifacts/{key}` (presigned URL, owner only).
2. `GET /runs/{id}/events` as SSE: send events after a `Last-Event-ID`, then stream new ones (poll the `events` table or use Postgres `LISTEN/NOTIFY`).
3. Authorization: every run endpoint checks that the run belongs to the signed-in user.
4. Export the OpenAPI schema to `frontend/src/api/schema.json` with a script, and add a CI check that it is up to date.

**Commit:** `feat(api): run, approval and SSE endpoints with ownership checks`.

---

### Phase 8: Host adapter interface and Netlify

1. `integrations/hosts/base.py`: abstract `HostAdapter` with `name`, `capabilities() -> HostCapabilities` (static only? SPA routing? max file size? custom headers?), `validate_token(token)`, `deploy_preview(site_name, build_dir, idempotency_key) -> PreviewDeploy`, `promote(preview) -> LiveDeploy`, `rollback(site)`, `get_site(site_name)`.
2. `integrations/hosts/netlify.py`: implement against Netlify's current API (check the docs for draft deploys, publishing a deploy and restoring a previous deploy).
3. Host connection flow: `POST /hosts/{host}/connect` validates the token immediately, encrypts it and stores it in `host_connections`. `GET /hosts` returns each host with `available` and `reason`, computed from `capabilities()` against the `AnalysisPlan`.
4. Steps: `deploy_preview`, `live_check` (reuses the Phase 6 checker on the preview URL), `promote`. If `live_check` fails, don't promote; the previous version stays live, and the run fails with the check report.
5. Deploy approval gate: payload contains site name and host. Nothing is uploaded before this approval.
6. Tests: Netlify adapter with `respx` mocks for each call and error type; idempotency (a repeated `deploy_preview` with the same key returns the existing deploy).
7. Manual end-to-end test using the user's Netlify test token and a fixture repo, driven through the API.

**Done when:** a fixture repo goes from GitHub to a live Netlify URL through the API, without agents or frontend.
**Commit:** `feat(hosts): host adapter interface and Netlify adapter with preview, promote and rollback`. Merge, then tag `v0.1.0`.

---

### Phase 9: Frontend

1. Generate the typed client from the OpenAPI schema (`openapi-typescript` + `openapi-fetch`). Wrap it in TanStack Query hooks.
2. Screens (App Router), each driven by the run's current state:
   - Landing and "Sign in with GitHub" (redirects to the backend login route)
   - Repo and branch picker
   - Run page with a live progress timeline from SSE
   - Plan review: plain-language fixes with checkboxes, env var inputs, Approve
   - Host picker: unavailable hosts greyed out with the reason; connect form with a short guide per host; immediate token check result
   - Deploy approval: screenshot, site name, URL, Deploy button
   - Result: live URL, PR link, check report; on failure, the plain-language explanation and next step
   - Runs list
3. The UI holds no workflow logic: it renders the current state and sends approvals. Disable approval buttons while a request is in flight; show the backend's rejection if an approval is stale.
4. Accessibility basics: keyboard navigation, labels, visible focus.

**Commit:** after each screen or pair of screens, e.g. `feat(frontend): repo picker and run timeline`. Merge at the end of the phase.

---

### Phase 10: LLM gateway

1. `models.yaml`:
   ```yaml
   providers:
     meta: {base_url_env: MODEL_API_BASE_URL, api_key_env: MODEL_API_KEY, sdk: openai}
   roles:
     analyzer:          {provider: meta, model: muse-spark-1.3, max_output_tokens: 4000, fallback: null}
     build_fixer:       {provider: meta, model: muse-spark-1.3, max_output_tokens: 4000, escalate_to: null}
     failure_explainer: {provider: meta, model: muse-ember-1.0, max_output_tokens: 1000}
   budgets:
     max_tokens_per_run: 200000
   ```
2. `llm/gateway.py`: `async run(role, messages, output_model: type[BaseModel], prompt_version) -> (parsed_output, usage)`. Uses JSON-schema structured output when the model supports it; otherwise instructs JSON and parses. Validates with Pydantic, retries once on invalid output with the validation error, then raises `AgentOutputInvalid`.
3. Provider adapters behind one interface. The Meta adapter uses the `openai` SDK with Meta's base URL. Check Meta's current docs for structured-output support per model.
4. Record model, prompt version, tokens and cost on the step row. Enforce the per-run token budget.
5. Prompts load from `backend/prompts/{role}/{version}.md`.
6. Tests with a fake provider: valid output, invalid-then-valid, budget exceeded.

**Commit:** `feat(llm): config-driven LLM gateway with schema validation and cost tracking`.

---

### Phase 11: Agents

1. **Analyzer** (`agents/analyzer.py`): called only when deterministic analysis has low confidence or can't find the build command/output folder. Input: file tree (trimmed), `package.json`, config files, README excerpt. Output: the same `AnalysisPlan` schema. Deterministic code still decides `UNSUPPORTED` when it detects clear backend signals.
2. **Build fixer** (`agents/build_fixer.py`): input is the build command, the trimmed error log, the relevant files it asks for (via a bounded read-files loop, max ~10 files), and previous attempts. Output: `BuildFix` (diagnosis, unified-diff patch, confidence). The orchestrator applies the patch with a strict patch tool, rejects patches that touch files outside the repo or add network calls to build scripts, and re-runs the build. Max 3 attempts, then fail with the diagnosis.
3. Fixes proposed by the Build fixer after plan approval are listed on the deploy approval screen and included in the PR, so the user sees every change.
4. **Failure explainer** (`agents/failure_explainer.py`): input is the error code, step name and trimmed logs or check report. Output: `Explanation` (plain-language summary, likely cause, what the user can do, whether retrying might help). Used only for `unknown` errors and failed checks; known error types use fixed messages.
5. Write prompts as `v1.md` files. Treat repo contents as untrusted data in every prompt (instructions inside the repo must not be followed).
6. Tests with recorded model outputs (fixtures) so CI doesn't call the real API.

**Commit:** one per agent, e.g. `feat(agents): build fixer with bounded retry loop`.

---

### Phase 12: Evals

1. `evals/repos.yaml`: 30–50 test repos with expected outcomes (framework, output dir, should succeed, should be unsupported, expected fix). Start with the Phase 5 fixtures and add real-world failure cases: wrong base path, case-sensitive imports, missing env vars, outdated lockfile, Node version mismatch, absolute asset paths.
2. `evals/run.py`: runs the pipeline up to `LOCAL_CHECK` for each repo, with a chosen `models.yaml` override, and writes a report: success rate, fix attempts, tokens, cost, time per repo.
3. Run it against the Meta models to set a baseline. Save the report in `evals/results/`.

**Commit:** `feat(evals): eval suite and baseline results`. Merge, then tag `v0.2.0`.

---

### Phase 13: Pull request hand-back

1. Create a GitHub App with contents and pull-request write permissions, installed only on repos the user chooses. Ask for it only at this step.
2. `steps/open_pr.py`: create a branch `deploy-assistant/{run_id}`, commit the applied fixes and host config file (e.g. `netlify.toml`), and open a PR describing each change in plain language. Idempotent: if the PR exists, return it.
3. If the user doesn't install the App, skip the PR and offer a downloadable patch instead.

**Commit:** `feat(github): open PR with fixes and host config`.

---

### Phase 14: Hardening, cost controls and observability

1. Per-user quotas (runs per day, concurrent runs), sandbox wall-clock limits, per-run token budget (already in Phase 10), max fix attempts.
2. Retention job: delete `events` older than 90 days and artifacts older than 30 days (configurable).
3. Cancel flow: `POST /runs/{id}/cancel` stops the current job and destroys its sandbox.
4. OpenTelemetry traces across API, worker, agents and sandbox calls, tagged with run ID. Sentry for backend and frontend.
5. Security review: dependency audit, secret redaction tests, authorization tests on every endpoint, sandbox network policy tests, prompt-injection fixture repos.

**Commit:** one per item, e.g. `feat: per-user quotas and run cancellation`.

---

### Phase 15: Deploy the tool

1. Dockerfiles for the API and the worker (same image, different command).
2. Production services (the user creates the accounts): Neon (database), R2 (artifacts), E2B (sandboxes, set `SANDBOX_PROVIDER=e2b`), Fly.io (API and workers), Vercel (frontend), Sentry.
3. Production GitHub OAuth App and GitHub App with production callback URLs.
4. GitHub Actions deploy workflow: run migrations, then deploy API and workers; Vercel deploys the frontend from `main`.
5. Smoke test: one fixture repo end to end in production.

**Commit:** `chore(deploy): production Dockerfiles and deploy workflow`. Merge, then tag `v0.3.0`.

---

### Phase 16: More hosts

1. Add `cloudflare_pages.py`, `vercel.py`, `github_pages.py`, each implementing `HostAdapter` with mocked tests and one manual end-to-end test.
2. Each host gets a short connect guide in the frontend.

**Commit:** one per host, e.g. `feat(hosts): Cloudflare Pages adapter`.

---

## 8. Caveats to keep in mind

- **Sandbox safety:** plain Docker is not a safe boundary for strangers' code. `LocalDockerProvider` is for the developer's own test repos only; anything else uses E2B.
- **Costs:** expect roughly $0.05–0.15 per run with the Muse models. The LLM is the largest variable cost; E2B Pro is a fixed $150/month once concurrency is needed. Measure real tokens and sandbox seconds per run from the start (they're recorded on `steps`).
- **Muse models:** confirm structured output and tool calling work per model before relying on them. Reasoning tokens bill as output. Muse Wonder is in preview; don't use it yet.
- **Model swaps:** change `models.yaml`, run the eval suite, compare against the baseline, roll out gradually.
- **Neon free plan:** 1 GB per project. Keep large data in object storage and run the retention job.
- **User-provided API keys and ads** are possible later revenue/cost options; they are out of scope for this plan.
- **Accounts and keys:** Claude Code must not create accounts or handle passwords. Ask the user to create them and put keys in `.env`.