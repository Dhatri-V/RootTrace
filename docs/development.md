# Development setup

CloudRCA-Agent is developed and run locally with Python 3.12 and `uv`. Running it needs no Node.js, Docker, or container runtime. The React dashboard is built from `frontend/` into `backend/src/cloudrca_backend/console/`, and the build is committed.

## Change the dashboard

Needs Node.js 22.13 or newer. `npm run dev` shows changes live and uses the API on port 8000. Commit the result of `npm run build` with the source; CI fails when they differ.

```bash
cd frontend
npm ci
npm run dev
npm run lint && npm run format:check && npm test && npm run build
```

## Install

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install uv
.venv/bin/uv sync --extra dev
cp .env.example .env
```

The application reads settings from the process environment; it does not read `.env` itself. Export the settings in each terminal before starting the API, for example `set -a; source .env; set +a`. The API needs `CLOUDRCA_PROFILE`, `CLOUDRCA_DATA_DIR`, `CLOUDRCA_KNOWLEDGE_DIR`, `CLOUDRCA_JCODE_BINARY`, the Qwen specialist settings, and the main-RCA settings `CLOUDRCA_GLM_*` (OpenRouter by default, with the key in the variable named by `CLOUDRCA_GLM_API_KEY_ENV`) to analyze jobs; without them, jobs fail with a message naming the missing setting. The supported profiles are `development`, `test`, and `demo`. Do not commit `.env` or provider credentials.

## Run locally

Start the backend in one terminal:

```bash
.venv/bin/cloudrca-api
```

Start the dashboard in another:

```bash
.venv/bin/streamlit run streamlit_app.py
```

The dashboard uses `CLOUDRCA_BACKEND_URL` (default `http://localhost:8000`) to reach the existing backend APIs.

## Quality checks

Run these commands from the repository root:

```bash
.venv/bin/uv run ruff check backend src scripts tests streamlit_app.py
.venv/bin/uv run mypy backend/src src
.venv/bin/uv run pytest
git diff --check
```

For deterministic evaluation coverage, run:

```bash
.venv/bin/uv run python scripts/run_evaluation.py
```
