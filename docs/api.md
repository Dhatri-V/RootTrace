# API and job persistence

Issue #18 adds a local FastAPI service with a durable SQLite job store. Start it with:

```bash
cloudrca-api
```

Set `CLOUDRCA_API_DATABASE` to choose the database path. The service listens on `http://127.0.0.1:8000`; its interactive schema is at `/docs`.

- `POST /api/v1/analysis-jobs` queues an analysis.
- `GET /api/v1/analysis-jobs/{job_id}` reads its durable state.
- `POST /api/v1/analysis-jobs/{job_id}/artifacts?kind=report` stores a JSON event, finding, incident, graph, report, or run record.
- `POST /api/v1/analysis-jobs/{job_id}/uploads?filename=logs.txt` stores raw request-body bytes and returns an upload id; `GET .../uploads/{upload_id}` downloads them.

`cloudrca-api` runs the production RCA pipeline (`cloudrca_backend.pipeline`) for every analysis job: dataset loading → normalization → routing → incident grouping → A1/A2/A3 specialists per incident → cross-layer correlation → main RCA → report validation and rendering. Its run summary, events, incidents, findings, correlation graphs, and reports are stored as job artifacts in one transaction and served by the existing incident, finding, evidence, graph, report, and job-artifact endpoints.

Job status reflects what was actually analyzed: `completed` when every incident received a validated report or was explicitly marked `insufficient_evidence` (specialists found no anomaly, so no root cause is inferred); `partial` when some incidents failed or exceeded `CLOUDRCA_PIPELINE_MAX_INCIDENTS`; `failed` when the dataset has no supported events, the LLM runtime is not configured, or no incident could be analyzed. The job `error` field gives a safe reason with error codes only. Each incident payload carries its `analysis_outcome`.

`/healthz` only means the process is serving. `/readyz` separately reports database, JCode-binary, and main-RCA provider-key availability without returning any secret. Startup runs the versioned SQLite schema migration. Jobs run in-process; use an external worker before relying on this API for multi-process or high-volume production workloads.

## Approved rollback of the shop

Off unless `CLOUDRCA_SHOP_DEPLOY_COMMAND` (the shop's deploy tool) and `CLOUDRCA_SHOP_URL` are both set.

- `GET /api/v1/incidents/{incident_id}/rollback` returns the state and the safety checks. It never changes the shop.
- `POST /api/v1/incidents/{incident_id}/rollback` with `{"approver_name": "Asha", "version": "v2"}` approves undoing that version. This is the only way to start a rollback.

The server allows it only when the report's confidence is at least 0.7, a new error began within 60 minutes after the latest deployment, that deployment changed the failing service, an earlier working version exists, and test orders are failing now. These are fixed rules, checked again after the approval. Text from the AI is never run.

RootTrace places three test orders before and three after. The result is `recovered` only if every later order is saved, otherwise `not_recovered`. After 10 minutes without a result it shows `unknown` until one is saved. Each incident gets one attempt. A `blocked` approval changed nothing and can be given again. The deploy tool refuses if a newer commit is running by then. Test orders that succeed are real orders in the shop.

Without the login below, anyone who can reach the API can approve. Then keep it on your own machine or a trusted network.

## Fix pull request

Off unless `CLOUDRCA_FIX_REPOSITORY` and `CLOUDRCA_FIX_GITHUB_TOKEN` are both set; `.env.example` explains the token.

- `GET /api/v1/incidents/{incident_id}/fix-pull-request` returns the state. It never calls GitHub.
- `POST /api/v1/incidents/{incident_id}/fix-pull-request` with `{"approver_name": "Asha"}` opens the pull request.

The server allows it only after an approved rollback ended as `recovered`. GitHub builds a revert of the pull request that brought in the bad commit. Each bad commit gets one pull request, even with several clicks or incidents. If a failed attempt is tried again, an existing one is reused. RootTrace never merges it.

The root cause, the cited log lines and the test order results become visible to everyone who can see the repository. Known secrets are hidden first. If one deployment carried several merged pull requests, only the last is reverted, so the reviewer must check that.

## Optional GitHub login

Off until `GITHUB_CLIENT_ID` and `GITHUB_CLIENT_SECRET` are set; `.env.example` lists all five settings. With an incomplete setup the server refuses to start.

- Everyone on the team sees the same incidents, including those from AWS and those from before the login was turned on.
- Roles: `pending` (no access, the default for new people), `viewer` (read only), `engineer` (also run analyses, review and approve a rollback), `admin` (also change roles on the Team page). Accounts in `ROOTTRACE_GITHUB_ADMIN_IDS` are always admins.
- Reviews and rollback approvals record the signed-in GitHub account and ignore any typed name.
- Programs that watch logs send a key from `CLOUDRCA_INGEST_KEYS` as `X-API-Key`. It can only upload a dataset and start its analysis. For `watch_live.py` and `aws/shop.sh watch`, put the key in `ROOTTRACE_API_KEY`.
- Sessions last 8 hours, and signing out ends them on the server. Every change needs the `X-CSRF-Token` value from `GET /auth/me`.
