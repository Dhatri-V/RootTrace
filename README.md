# RootTrace

**RootTrace** (product name: **CloudRCA**) finds out why a cloud application broke. It reads application logs, database errors and server metrics, lets AI agents check each layer (database, VM, hypervisor), links the clues in time, and reports the **root cause** and **suggested fixes**. Every claim must cite a real log line from the input, or the answer is rejected.

Built by team **RootTrace** for **CODERED'26** (BMS Institute of Technology and Management), Niveus Solutions track, problem statement 2.

**See the full life cycle:** [from a commit to a verified fix, with proof for each stage](docs/sdlc.md).

## Quick start

**Prerequisites:** Python 3.12 (`>=3.12,<3.13`) and `uv`.

1. **Create a `.venv`, install `uv`, and sync dependencies:**

   **Windows (PowerShell):**
   ```powershell
   py -3.12 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install uv
   .\.venv\Scripts\uv.exe sync --extra dev
   Copy-Item .env.example .env
   ```

   **Linux / macOS:**
   ```bash
   python3.12 -m venv .venv
   .venv/bin/python -m pip install uv
   .venv/bin/uv sync --extra dev
   cp .env.example .env
   ```

2. **Load `.env` into your shell (optional for starting the UI, required for full AI RCA):**
   The application reads settings from the process environment and does **not** automatically load `.env`. Load `.env` into each terminal before starting `cloudrca-api` if you want those settings active:

   **Windows (PowerShell):**
   ```powershell
   Get-Content .env | Where-Object { $_ -and -not $_.StartsWith('#') } | ForEach-Object {
     $name, $value = $_ -split '=', 2
     Set-Item -Path "Env:$($name.Trim())" -Value $value.Trim()
   }
   ```

   **Linux / macOS:**
   ```bash
   set -a; source .env; set +a
   ```

3. **Start the API and open the web console:**

   **Windows (PowerShell):**
   ```powershell
   .\.venv\Scripts\cloudrca-api.exe
   ```

   **Linux / macOS:**
   ```bash
   .venv/bin/cloudrca-api
   ```

   Open `http://127.0.0.1:8000/` (or `http://localhost:8000/`).

   > **API/console vs. full AI-powered RCA:** Starting `cloudrca-api` and browsing the web console works without AI provider credentials. However, executing **full AI-powered RCA** (including on the bundled sample incident) requires **JCode**, a configured **Qwen specialist endpoint**, and a configured **OpenAI-compatible main-RCA endpoint** (Google Gemini through `CLOUDRCA_GLM_*` and `GEMINI_API_KEY`) with valid credentials in the process environment. Without them, analysis jobs finish as `failed` with an error naming the missing setting.

## What it does

```text
uploaded JSON / JSONL logs
  -> normalization and layer routing
  -> A1 database, A2 VM, and A3 hypervisor specialists
  -> orchestration and incident grouping
  -> temporal, topology, and cross-layer correlation
  -> main RCA reasoning and report
  -> FastAPI persistence/query API and web console / Streamlit dashboard
```

Specialist observations, hypotheses, components, time ranges, and evidence are validated before they can become part of an incident or report. Both the built-in web console and the optional Streamlit dashboard reuse the ingestion/analysis and incident-query APIs; they do not replace or duplicate the backend workflow.

## Features

- **Log and metric ingestion:** Accepts AIOps2025-shaped JSON or JSONL uploads (up to 10 MiB), normalizes records, deduplicates entries, and reports accepted/rejected counts.
- **Layer routing and incident grouping:** Routes events across `application`, `database`, `vm_guest_os`, and `host_hypervisor` layers (`config/routing/aiops2025.yaml`), detects anomaly signals, and groups related events into candidate incidents.
- **Layer-isolated specialist agents (`A1`, `A2`, `A3`):** Runs Database (`A1`), VM (`A2`), and Hypervisor (`A3`) specialists over JCode using a Qwen-compatible endpoint, each restricted to its own layer's evidence.
- **Cross-layer correlation:** Links events across layers by time order, topology, and shared components into a correlation graph.
- **Evidence-grounded main RCA and reporting:** Synthesizes probable root cause, causal chain, alternative hypotheses, uncertainty, and remediations via JCode and Google Gemini (OpenAI-compatible main-RCA endpoint), validating schema compliance, acyclic causal chains, and that all cited evidence IDs exist in the supplied incident context and source events.
- **Durable FastAPI backend and built-in web console:** Persists jobs, uploads, events, findings, incidents, graphs, and reports in SQLite (`CLOUDRCA_API_DATABASE`, default `data/cloudrca.sqlite3`), exposes `/healthz`, `/readyz`, and `/api/v1/*` endpoints, and serves a light/dark web console at `/ui/` with an incident map, failure graph, agent walkthrough, evidence viewer, and JSON/Markdown report downloads (alongside an optional Streamlit dashboard).
- **Offline validation and evaluation tooling:** Includes deterministic pytest/Ruff/mypy checks, dataset profiling (`cloudrca-profile`), knowledge corpus CLI (`cloudrca-knowledge-refresh`), and an evaluation coverage scorecard (`scripts/run_evaluation.py`).

## Screenshots

### Dashboard

![RootTrace Dashboard showing incident metrics, incident map, latest root cause, and suggested fixes](docs/images/dashboard.jpg)

### Run analysis

![RootTrace Run analysis page with log upload dropzone and sample incident trigger](docs/images/run-analysis.png)

### Incident detail

![RootTrace Incident detail page showing root cause summary, Severity & Business Impact, and Investigation Quality Evaluation](docs/images/incident-detail.jpg)

*Captured from an integrated build showing the **Severity & Business Impact** panel alongside the root cause details and **Investigation Quality Evaluation**.*

## Technology stack

- Python 3.12
- FastAPI and Pydantic v2 for the local backend API and contracts
- SQLite for the local persistence implementation, with the selected retrieval/storage interfaces
- JCode CLI with a Qwen-compatible specialist runtime (`A1`/`A2`/`A3`) and a Google Gemini main-RCA agent
- Python RAG/retrieval, orchestration, incident grouping, and cross-layer correlation components
- React dashboard (`/app/`, source in `frontend/`), the classic HTML/CSS/JS console (`/ui/`), plus Streamlit and Plotly for the optional local dashboard
- **Download PDF** on an incident prints that page as an A4 report through the browser, without extra software
- pytest, Ruff, and mypy for validation

Running the project does **not** require Docker, containers, or Node.js: the built dashboard is committed in `backend/src/cloudrca_backend/console/`. Only changing the dashboard needs Node.js 22.13 or newer; see `docs/development.md`.

## Input data

Use the web console (or API) to upload AIOps2025-shaped JSON or JSONL log/metric records (up to 10 MiB). Records the normalizer does not recognize are counted as rejected and reported in the job summary. For the demo shop on AWS, `examples/microservices-lab/aws/shop.sh watch` also sends its CloudWatch logs to RootTrace when its alarm fires. Keep credentials, production logs, and personally identifiable data out of the repository.

The committed fixtures are sanitized, reduced examples for deterministic tests. Dataset provenance and compatibility notes are in [docs/dataset-validation](docs/dataset-validation).

## Local installation

See `## Quick start` above to create the `.venv` with Python 3.12 and `uv`, sync dependencies (`--extra dev`), and copy `.env.example` to `.env`.

### Environment configuration and AI runtime requirements

The application reads configuration from the process environment and does **not** automatically load `.env`. Load `.env` into your shell before starting `cloudrca-api` when running AI-backed analysis, and never commit `.env` or credentials.

To start the API and view the web console, no AI credentials are needed. To execute **full AI-powered RCA** on uploaded data or the bundled sample, the process environment must provide:

1. **Core paths and profile:** `CLOUDRCA_PROFILE` (`development`, `test`, or `demo`), `CLOUDRCA_DATA_DIR`, and `CLOUDRCA_KNOWLEDGE_DIR`.
2. **JCode CLI:** `CLOUDRCA_JCODE_BINARY` (default `jcode`), installed and reachable on `PATH` (or set to its executable path).
3. **Qwen specialist endpoint:** `CLOUDRCA_QWEN_PROVIDER_PROFILE`, `CLOUDRCA_QWEN_BASE_URL` (for example `http://localhost:11434/v1` for local Ollama), and `CLOUDRCA_QWEN_MODEL` (plus `CLOUDRCA_QWEN_API_KEY_ENV` and its key if using a remote endpoint).
4. **Main-RCA endpoint and credentials (`CLOUDRCA_GLM_*`):** `CLOUDRCA_GLM_PROVIDER_PROFILE`, `CLOUDRCA_GLM_BASE_URL`, `CLOUDRCA_GLM_MODEL`, `CLOUDRCA_GLM_API_KEY_ENV`, and the referenced API key variable (`GEMINI_API_KEY` by default; `.env.example` sets Google Gemini 3.8 Flash. The `CLOUDRCA_GLM_*` names are historical and any OpenAI-compatible provider works).

See [.env.example](.env.example) for all available setting names and [docs/development.md](docs/development.md) for the concise developer setup.

## Run the local demo

In Terminal 1 from the repository root, load `.env` using the shell command in `## Quick start` (if running AI analysis) and start the API:

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\cloudrca-api.exe
```

**Linux / macOS:**
```bash
.venv/bin/cloudrca-api
```

Analysis calls the A1/A2/A3 Qwen specialists and the main-RCA agent through JCode. Main RCA uses Google's Gemini 3.8 Flash via `https://generativelanguage.googleapis.com/v1beta/openai/`; set `GEMINI_API_KEY` in your gitignored `.env` and keep `CLOUDRCA_GLM_API_KEY_ENV=GEMINI_API_KEY`. The Qwen specialists remain configured separately with `CLOUDRCA_QWEN_*`. Provider timeouts and temporary errors, including HTTP 429 and 5xx responses, are retried up to the configured retry limit with bounded exponential backoff. For the main agent, a backup is on by default: if the main model fails this way once, the agent switches to the specialists' model, and the report names the model that wrote it. Set `CLOUDRCA_MAIN_RCA_FALLBACK=off` to retry the main model instead. Missing credentials and provider authentication failures finish as `failed` with a clear configuration error; normalized events and candidate incidents are still stored for inspection.

Open the dashboard at `http://127.0.0.1:8000/` (light and dark themes). It leads with numbers and charts: an **Overview** of all incidents, a page per incident with its timeline from the bad deployment to the fix, requests, response times, server load, the suspected commit and the rollback approval, the **Incidents** history, and **Run an analysis**.

The classic console at `http://127.0.0.1:8000/ui/` has every detail of a report, the reviews and the team page. It provides a **Dashboard** with an incident map, an **Incidents** list, each incident's root cause, fixes, agent walkthrough, timeline, and evidence, and a **Run analysis** page with log upload and a bundled sample incident.

Optionally, Terminal 2 starts the older Streamlit dashboard:

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\streamlit.exe run streamlit_app.py
```

**Linux / macOS:**
```bash
.venv/bin/streamlit run streamlit_app.py
```

Open the local URL printed by Streamlit (normally `http://localhost:8501`). The dashboard connects to `http://127.0.0.1:8000` by default; set `CLOUDRCA_BACKEND_URL` in `.env` if the API is elsewhere.

### Short walkthrough

These steps use the classic console at `http://127.0.0.1:8000/ui/`. No API keys yet? Click **Open example** on the Dashboard or **Run analysis** page. It opens a real analysis of the sample incident that was saved earlier, and it is labelled as saved. No AI is called.

1. Open **Run analysis** in the web console navigation.
2. Either drop or choose a JSON/JSONL file under **Upload your logs**, or click **Use the sample** under **Try the sample incident** to load the bundled `redis_vm_cpu_incident.jsonl` fixture. (The bundled sample does not produce a complete RCA report without the required JCode, Qwen specialist, and Gemini main-RCA runtime configured.)
3. Click **Start analysis** and follow the progress stages (`Uploaded` → `Queued` → `Analyzing` → `Report ready`). If a job fails, use **Retry** or **Analyze another file**.
4. When analysis finishes, click **View root cause** (or open **Incidents**) to inspect the **Incident map**, **Root cause and fixes**, **How the agents worked**, **Timeline**, **Evidence**, and **Findings** tabs. Use **Download JSON** or **Download Markdown** to export the report where available. Incidents where specialists found no anomaly are marked *Not enough evidence* (`insufficient_evidence`) and have no report.
5. Treat observations as directly evidenced and hypotheses as explicitly labeled inferences.

## Deployment evidence

From a full RootTrace Git checkout with the development environment installed, run either command below.

```bash
uv run python scripts/demo_deployments.py
uv run python scripts/demo_deployments.py --serve
```

The offline demo uses a temporary SQLite database, synthetic deployments and an error in `config/samples/deployment_errors.jsonl`. It compares real commits `eba823c` and `1398b9f`. Expect an orders error 240 seconds after deployment and a reference to line 55 of `examples/microservices-lab/orders/app.py`. The synthetic error illustrates a match and makes no claim about that commit causing a real incident. The demo deliberately omits model settings, so the RCA job shows failed and the incident shows not analyzed. Deployment evidence remains available. With `--serve`, open the printed incident URL on localhost port 8010. Stop with Ctrl+C.

### Import deployments into your running API

With `CLOUDRCA_SHOP_DEPLOY_COMMAND` and `CLOUDRCA_SHOP_URL` set, the API reads the shop's own change records before each analysis, so nothing needs importing. If the shop cannot answer, the analysis uses the records already saved. For other apps, or with the queue and worker setup, import them as below.

Before starting the API or worker that analyzes jobs, optionally set `CLOUDRCA_SOURCE_ROOT` to the absolute root of a trusted local Git checkout with Git on PATH. For the shop use the RootTrace repository root. Only enable this for a checkout whose history is safe for all API users to read. Source excerpts persist in incident and report artifacts and downloads. File filtering and credential redaction are best effort. Restrict access to the API and import only trusted records.

The endpoint uses the same X-API-Key check as live logs. Configure the server with CLOUDRCA_INGEST_KEYS and set ROOTTRACE_INGEST_KEY in your client environment to one corresponding value. Without a configured key, ingestion returns 401. Post one JSON object per request before analyzing or replaying a dataset. In PowerShell, use either input file.

```powershell
$records = "config/samples/deployments.jsonl"
# $records = "examples/microservices-lab/.deploy/changes.jsonl"
Get-Content -Encoding UTF8 $records | Where-Object { $_.Trim() } | ForEach-Object {
    Invoke-RestMethod -Method Post -Headers @{ "X-API-Key" = $env:ROOTTRACE_INGEST_KEY } -Uri "http://127.0.0.1:8000/api/v1/deployments" -ContentType "application/json; charset=utf-8" -Body $_ -ErrorAction Stop
}
```

Each record needs `service`, `version`, a hexadecimal Git `commit`, `author`, UTC `deployed_at` and repository-relative `files_changed`. Shop records use lab-relative paths. Without services_changed, service identifies the affected service. When services_changed is supplied, only its entries qualify. An empty list matches nothing, and the shop's group name is never added to its list. The endpoint also accepts previous_commit, healthy, summary, action (deploy or rollback), and an optional unified diff up to 64 KiB. The shop records a redacted diff at deployment time. The backend prefers this patch, so a worker can display lines without a Git checkout. Reposting a service/version/commit at the same instant is idempotent. Use a distinct timestamp for each redeployment.

For each service, the latest deployment strictly before its first observed ERROR or CRITICAL event qualifies within `CLOUDRCA_DEPLOYMENT_LOOKBACK_HOURS` (default 24, range 1 to 8760). Equal timestamps between candidates sort by a stable identity hash. Health is informational. The panel shows up to ten errors per match. No qualifying record yields **No recent change found**.

When no usable recorded diff is available, Git compares the previous deployment with the deployed commit, or uses its first parent when the previous commit is omitted. Retrieval has a five-second budget across up to ten matches per job, eight file paths, 64 KiB of patch data and 80 changed lines per match. Only supported text source files are shown. Missing history, an unset checkout, empty changes or an unavailable patch yield **Source diff unavailable** without removing the suspected deployment. Trace highlights require a path and deployed line number in the error text.

## Horizontal scaling demo

```bash
.venv/bin/uv run python scripts/scaling_demo.py
```

Twelve incidents arrive at once. The demo runs them with one worker, then lets RootTrace add workers as the queue grows, up to three. It uses the real worker loop and job store, with every worker in its own process. The queue is a local stand-in for Amazon SQS and the AI time is simulated, so it is free and works offline. It shows how the workers share jobs, not how fast the AI models are.

On AWS, `deployment/terraform/services.tf` applies the same limits to the worker service. That has not been load tested.

## Tests and evaluation

Run the full local validation suite:

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\uv.exe run pytest
.\.venv\Scripts\uv.exe run ruff check backend src scripts tests streamlit_app.py
.\.venv\Scripts\uv.exe run mypy backend/src src
git diff --check
```

**Linux / macOS:**
```bash
.venv/bin/uv run pytest
.venv/bin/uv run ruff check backend src scripts tests streamlit_app.py
.venv/bin/uv run mypy backend/src src
git diff --check
```

Run the deterministic evaluation coverage scorecard with:

**Windows (PowerShell):**
```powershell
.\.venv\Scripts\uv.exe run python scripts/run_evaluation.py
```

**Linux / macOS:**
```bash
.venv/bin/uv run python scripts/run_evaluation.py
```

The scorecard reports which pipeline stages have deterministic fixture coverage. It deliberately does **not** claim root-cause accuracy, precision, recall, F1, live-provider latency, or model-token cost: there is no end-to-end labeled RCA ground truth in the repository and CI does not call live providers. Do not present those metrics without collecting the required labeled data and measurements.

## Limitations

- Live CloudWatch input works only for the demo shop in `examples/microservices-lab`. Other apps need their logs uploaded.
- Provider-backed analysis requires your own configured, reachable provider endpoint and credentials. Automated tests script the LLM responses from each prompt's input; they verify pipeline wiring and evidence validation, not live model behavior.
- Each job analyzes at most `CLOUDRCA_PIPELINE_MAX_INCIDENTS` incidents (default 10, highest severity first); the rest are stored as `not_analyzed` and the job is marked `partial`. Knowledge-base retrieval is not yet passed to the main RCA step.
- Jobs run in-process inside the API; a long LLM-backed job occupies that process until it finishes.
- The repository currently has no end-to-end labeled RCA ground truth, so it makes no accuracy, precision, recall, or F1 claim.
- The local persistence/runtime configuration is intended for demonstration and development; assess operational persistence, provider reliability, security, and scaling before production use.
- Evidence-backed output reduces unsupported claims, but reported hypotheses remain hypotheses rather than confirmed facts.

## Team

### 1. Dhatri V — Core Platform & Repository Owner
- Built the multi-agent RCA pipeline, including data ingestion, normalization, layer routing, and incident grouping.
- Implemented the A1, A2, and A3 specialist agents and the main RCA agent with evidence validation.
- Developed the browser-based console.
- Managed repository setup, continuous integration (CI), branch protection, and integration of team members' pull requests.

### 2. Abhishek Adiga TR — Team Lead
- Integrated Google Gemini into the main RCA agent with retry mechanisms and error handling (#26).
- Developed an evaluation framework against a Gemini baseline using known-fault scenarios (#28).
- Implemented incident replay functionality (#23).
- Implemented critical incident alerts with an analysis freeze mechanism (#25).

### 3. Sumedha K H — Human-in-the-Loop Features
- Implemented acceptance and rejection of root cause hypotheses (#21).
- Developed the investigation quality scoring mechanism (#22).
- Implemented individual approval and rejection of recommended fixes (#24).
- Surfaced engineer review decisions for each incident alongside AI-generated conclusions.
- Developed fault scenarios using a microservices demonstration application (#20).

### 4. Nidhi P C — Impact Analysis & Documentation
- Implemented incident severity assessment and business impact analysis (#27).
- Prepared the README and project setup guide (#4).
- Documented application features and demonstration procedures.

## Credits

RootTrace builds on CloudRCA. The early job API and persistence, the main RCA agent, RCA report rendering and the local knowledge (RAG) pipeline were written by **Dhyan S Kanapadi**.

## Further documentation

- [Software life cycle (SDLC)](docs/sdlc.md)
- [Development setup](docs/development.md)
- [Dataset validation and provenance](docs/dataset-validation)
- [Architecture decisions](docs/architecture)
- [Evaluation coverage](evaluation/README.md)
