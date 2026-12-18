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

## Quality checks

- Backend: `uv run ruff check . && uv run pyright && uv run pytest`
- Frontend: `pnpm lint && pnpm typecheck && pnpm build`

Never commit `.env`, keys or tokens.
