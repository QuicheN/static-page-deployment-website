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

## Quality checks

- Backend: `uv run ruff check . && uv run pyright && uv run pytest`
- Frontend: `pnpm lint && pnpm typecheck && pnpm build`

Never commit `.env`, keys or tokens.
