# AI deployment assistant for static sites

Takes a static website from a GitHub repo to a live public URL on your own hosting account. AI agents propose fixes, deterministic code applies and checks them, and you approve the key decisions. See [BUILD_PLAN.md](BUILD_PLAN.md) for the full design.

## Prerequisites

Git, Node.js LTS with pnpm (`corepack enable`), Python 3.12+ with [uv](https://docs.astral.sh/uv/), Docker.

## Setup

```bash
cp .env.example .env          # fill in values as phases require them
docker compose up -d          # Postgres 17 + SeaweedFS S3 (bucket: artifacts)

cd backend
uv sync
uv run playwright install chromium
uv run alembic upgrade head   # create the database schema
uv run pytest
uv run uvicorn app.main:app --reload   # API on :8000, try /health

cd ../frontend
pnpm install
pnpm dev
```

Local service defaults: Postgres `postgresql+asyncpg://app:app@localhost:5432/app`; SeaweedFS S3 API `http://localhost:8333` (access key `localdev`, secret `localdevsecret`, bucket `artifacts`; dev-only credentials from `docker/seaweedfs-s3.json`).

## Sign in with GitHub (local)

1. Create a GitHub OAuth App at https://github.com/settings/developers with homepage `http://localhost:3000` and callback `http://localhost:8000/auth/github/callback`.
2. In `.env` set `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` from that app, plus:
   - `SESSION_SECRET`: at least 32 random characters, e.g. `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`
   - `SECRET_ENCRYPTION_KEY`: `cd backend && uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
3. Only read-only access (`read:user`) is requested, so public repositories only for now.

## Sandboxes

Untrusted repository code runs only in a disposable sandbox with no secrets and no network by default.
- `SANDBOX_PROVIDER=local_docker` (default): development only, for your own test repos. Builds `docker/sandbox/Dockerfile` on first use. Docker cannot filter by hostname, so any network policy other than "none" gives full internet.
- `SANDBOX_PROVIDER=e2b` (with `E2B_API_KEY`): use this for any repository you do not own. Not yet exercised against the live service.

## Analysis, build and browser check

- `evals/fixtures/` holds the test sites: a Vite app, plain HTML, a site that needs a backend, a broken build, and three tiny sites for the browser checker (healthy, console error, broken asset).
- The build step installs dependencies with registry-only network access, cuts the network, then builds with the approved public env vars. Plain HTML is copied without running any code.
- The local check serves the build on `127.0.0.1` and opens it in headless Chromium (`uv run playwright install chromium` once). It checks HTTP 200, a non-empty body, uncaught errors, console errors, failed requests and one click, and takes a full-page screenshot. The browser cannot reach localhost or private addresses other than the site itself. This runs on the worker's machine, so as with the local Docker driver, use it for your own test repos only.

## API

Interactive docs at http://localhost:8000/docs. Every run endpoint is owner-only: someone else's run answers 404, exactly like a missing one.

- `GET /repos`, `GET /repos/{owner}/{repo}/branches`: the signed-in user's GitHub repos and branches.
- `POST /runs`, `GET /runs`, `GET /runs/{id}`: start, list and inspect runs. A run waiting for the user shows `awaiting: {gate, step_attempt}`.
- `POST /runs/{id}/approvals/{gate}` with `{step_attempt, payload}`: approve `plan`, `host` or `deploy`. 409 if the run is not at that gate or the approval is stale; 422 if a plan approval names fixes or variables the plan did not offer.
- `POST /runs/{id}/cancel`, `GET /runs/{id}/artifacts/{key}` (a 15-minute download link for a file one of the run's steps produced).
- `GET /runs/{id}/events`: Server-Sent Events. Reconnect with `Last-Event-ID` to resume; a finished run ends the stream with an `end` event, and a reconnect to a finished run gets 204.

The frontend's typed client is generated from `frontend/src/api/schema.json`. After changing an endpoint run `cd backend && uv run python scripts/export_openapi.py` and commit the result; CI fails if it is stale.

## Hosts, the worker and a first real deploy

- Run the worker next to the API: `cd backend && uv run python -m app.worker_main`. The API only queues work; the worker does it (build, browser checks, deploy).
- `GET /hosts` lists hosting providers (Netlify first). Pass `?run_id=` to see which ones can serve that run's site. `POST /hosts/{host}/connect` with `{token}` checks the token with the host immediately and stores it encrypted; the API only ever shows its last four characters.
- A run asks for two more approvals after the local check: `host` (`{host}`, must be connected) and `deploy` (`{host, site_name}`). Nothing is uploaded to the host before the deploy approval. The upload is a preview; it is checked in the browser and only then made live. If the check fails, whatever was live before stays live.
- Pull requests are skipped for now (Phase 13); a finished run ends `DONE` with its live URL.
- Real Netlify check (uses your test account, creates and deletes a throw-away site): `RUN_LIVE_NETLIFY=1 NETLIFY_TEST_TOKEN=... uv run pytest tests/test_netlify_live.py -s`.
- Full run through the running API against a public GitHub repo: start the API and worker, sign in once in the browser at `/auth/github/login`, then see the top of `backend/scripts/drive_run.py`.

## LLM gateway

- Agents never name a model or import a provider SDK. They call `LlmGateway.run(role, messages, OutputModel, prompt_version)` and get back a validated object plus the usage.
- `backend/models.yaml` says which model each role uses, the per-run token budget and the prices. Change a model there; no code changes.
- Prompts are files: `backend/prompts/{role}/{version}.md`. The version is recorded on the step row.
- Put your key in `.env` as `MODEL_API_KEY` (never commit it). The base URL defaults to Meta's `https://api.meta.ai/v1`; set `MODEL_API_BASE_URL` only to point somewhere else. The app starts without a key and fails with a clear message the first time an agent needs one.
- A bad answer is retried once with the validation error shown to the model, then fails with `agent_output_invalid`. Every call counts towards the run's budget (reasoning tokens included); once it is spent the next call is refused with `budget_exceeded`.
- A step reports its usage in its result (`usage=meter.snapshot()`); the worker adds it to the step row's `model`, `prompt_version`, `input_tokens`, `output_tokens` and `cost_usd`. Cost ignores the cached-input discount, so it can only be too high.
- Real-API check (costs a fraction of a cent): `cd backend && RUN_LIVE_LLM=1 uv run pytest tests/test_llm_live.py -s`.

## Agents

Three agents, all called through the gateway. Code decides; agents only propose, and every proposal is checked before it is used. Everything from a repository (files, logs, names) goes into prompts wrapped as untrusted data, with secrets scrubbed and `.env`-style files never shown.

- **Analyzer** (`app/agents/analyzer.py`): asked only when the deterministic analysis of a supported project has LOW confidence. Its commands must pass the same allowlist the build step enforces and its output folder must be a plain relative path; the result is capped at MEDIUM confidence so you always review it at the plan gate. Whether a project is unsupported is never the model's call.
- **Build fixer** (`app/agents/build_fixer.py`, loop in `app/steps/build.py`): when the build (not the install) fails, it may read up to ten project files and proposes one small patch. A patch may not touch `package.json`, lockfiles, `.npmrc`, `.github/` or `.env*`, and may not add network calls or commands to build config. It is applied with the strict patch tool and the build runs again with the network still cut. At most three attempts, then the run fails with the model's diagnosis. Fixes that worked are listed on the deploy approval screen and stored as `build_fixes.diff` for the pull request (Phase 13).
- **Failure explainer** (`app/agents/failure_explainer.py`, wrapper in `app/steps/explaining.py`): adds a plain-language explanation to `unknown` failures and failed browser checks. Known error codes keep their fixed messages. If the model is unavailable or over budget the original failure is returned unchanged.
- Prompts are `backend/prompts/{role}/v1.md`. Tests use recorded model answers; none of them call the real API.

## Evals

`evals/` measures how well the whole pipeline does on a fixed set of projects, so a change to a prompt, a model or the code can be judged by numbers instead of impressions.

- `evals/repos.yaml` lists 44 cases. Each says what a *good* assistant should do (build it, say it is unsupported, or fail with a clear reason), not what the code currently does. A case is a base folder plus a few files of its own (`evals/bases/`, `evals/fixtures/`, `evals/cases/<name>/`), so each only holds what differs. Cases marked `tier: stretch` are known or likely gaps and are reported apart.
- Run it from `backend/` with Docker up (it uses a throwaway database, the real worker, sandbox, browser check and model gateway; plan gates are approved automatically):
  - `uv run python ../evals/run.py --list`
  - `uv run python ../evals/run.py --label mine --repeat 3` (a full run costs a few tens of cents; `--repeat 3` shows which cases are not stable)
  - `--no-agents` runs deterministic code only; `--models path/to/models.yaml` tries other models; `--only NAME` and `--tier core` narrow it.
- Reports go to `evals/results/<label>.md` and `.json`: pass rate overall, by tier and by category, build success, fix attempts, tokens, cost and time per case.
- Adding a case: put its files in `evals/cases/<name>/` (build tools write `dist/`, `build/` and `out/`, which git ignores, so never commit those), add it to `repos.yaml`, and check it with `--only <name>`.

## Frontend

- Run it next to the API and worker: `cd frontend && pnpm install && pnpm dev` (http://localhost:3000). It calls the API at `http://localhost:8000`; set `NEXT_PUBLIC_API_URL` to change that. `FRONTEND_URL` in `.env` must match the address you open, because the backend only allows that origin.
- Sign in at the landing page. After GitHub approves you, the backend sets the session cookie and sends you back to the app.
- The UI holds no workflow logic. It renders the run's current state and sends approvals; the backend refuses stale ones and the UI shows the reason.
- After changing the API, regenerate the schema and types: `cd backend && uv run python scripts/export_openapi.py`, then `cd frontend && pnpm generate:api`.
- Tests for the pure logic: `pnpm test`.

## Quality checks

- Backend: `uv run ruff check . && uv run pyright && uv run pytest`
- Frontend: `pnpm lint && pnpm typecheck && pnpm test && pnpm build`

Never commit `.env`, keys or tokens.
