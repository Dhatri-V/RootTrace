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

## Authentication and ownership

The console uses GitHub OAuth authorization code flow. RootTrace exchanges the code with GitHub and verifies the resulting identity by requesting `https://api.github.com/user` with the transient access token. The stable numeric GitHub account ID is the identity key. RootTrace does not use JWT. It issues a cryptographically random session ID and secret; the database stores only a SHA-256 hash of the secret, while Starlette signs the expiring HttpOnly session cookie. Logout deletes the server-side session. Unsafe browser requests require the session CSRF token.

Configure a GitHub OAuth App with the exact `GITHUB_REDIRECT_URI` callback. Set `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `GITHUB_REDIRECT_URI`, `ROOTTRACE_SESSION_SECRET`, `ROOTTRACE_SESSION_TTL_SECONDS`, `ROOTTRACE_COOKIE_SECURE`, and comma-separated `ROOTTRACE_ALLOWED_ORIGINS`. `ROOTTRACE_GITHUB_ADMIN_IDS` is an optional list of numeric GitHub IDs to bootstrap initial admins; other first-time users receive viewer access. In production, all OAuth settings must be present, the callback and origins must use HTTPS, the session secret must contain at least 32 bytes, and secure cookies must be enabled. The checked-in `.env.example` contains placeholders only; production OAuth has not been exercised until real app credentials and the exact callback are supplied.

Analysis jobs and datasets are owned by the authenticated GitHub ID assigned by the server. Incidents, reports, artifacts, uploads, and their reviews inherit access through the owning job. A service API key used by `/api/v1/logs` creates resources under a service-specific owner namespace, separate from human accounts. Review writes require engineer or admin role and record the authenticated GitHub ID and profile display name; request-supplied reviewer names are rejected. Health and readiness endpoints remain public.

Schema migration adds nullable owner columns to existing jobs and datasets and a nullable reviewer ID to legacy review rows. Existing records are deliberately left unowned; they return not found to authenticated users. Operators must export and verify an ownership mapping from an authoritative source before any future backfill. This release provides no automatic reassignment and does not select an arbitrary account. Legacy review names remain visible as historical text but are marked `legacy-unverified` in the response because their authorship cannot be proven retroactively.

The local microservices-lab deployment history is used only by the local automatic rollback controller. AWS deployment commands are authorized by AWS IAM/SSM; that identity is not mapped to a GitHub OAuth user or the API owner model. No AWS or cloud deployment is performed by this API feature.
# Automatic shop rollback

An engineer-owned incident is checked for a single affected shop service, at least three matching failed-request evidence items, a recent deployment record for that service, a previous healthy deployment, and at least three sampled `POST /orders` requests with a before error rate of at least 50%. The API uses the local shop's `changes.jsonl` history and gateway/service JSON logs; AI recommendations are ignored.

The console starts the allowlisted command `python scripts/deploy.py rollback`. RootTrace checks the expected target again while the deploy tool holds its lock. Afterward it requires all three services to report ready, the deployment history to confirm the target, three real test orders to return `201` and exist in the orders SQLite database, and at least three post-rollback samples. The metric is `failed requests (HTTP 5xx) / all POST /orders requests`; the post rate must be at most 10% and fall by at least 30 percentage points. Missing telemetry, zero requests, and fewer than three samples are unverified, never zero-error measurements.

`GET /api/v1/incidents/{incident_id}/rollback` returns the persisted status. An authenticated engineer can start the one-time execution with `POST` to the same path. A durable unique incident key prevents repeat and concurrent attempts across restarts. Unsafe decisions and recovery failures are logged for the engineer and shown in the console.

## Incident rollback

`GET /api/v1/incidents/{incident_id}/rollback` requires an authenticated viewer who owns the incident. `POST` requires an authenticated engineer or admin who owns it. A caller cannot supply an approver identity; the server records the authenticated profile name and GitHub ID. Unauthorized and non-owned incidents are not exposed.

With the local microservices-lab adapter, RootTrace automatically checks completed engineer-owned analyses. It requires one affected shop service, at least three matching failed-request evidence items, a recent deployment for that service, an earlier healthy deployment, and sampled `POST /orders` traffic with a before error rate of at least 50%. It ignores AI recommendations and runs only the allowlisted `python scripts/deploy.py rollback` command. `ROOTTRACE_SHOP_PORT_OFFSET` can shift the local shop ports. The expected rollback target is checked again under the deploy tool's lock.

For an explicitly configured shop adapter, set both `CLOUDRCA_SHOP_DEPLOY_COMMAND` and `CLOUDRCA_SHOP_URL`; otherwise this approval mode is off. `GET` returns the safety checks without changing the shop. An engineer starts the approved rollback with `POST` JSON `{"version":"v2"}`. The server rechecks fixed rules: report confidence of at least 0.7, a new matching error within 60 minutes after the latest deployment, a changed failing service, an earlier working version, and failing test orders. The deploy command comes from server configuration, never from incident or AI text. The configured command should be an operator-controlled deploy tool.

The configured adapter places three real test orders before and three after rollback. It reports `recovered` only if all later orders return `201` and the rollback record confirms the approved commit; otherwise it reports `not_recovered`. An interrupted attempt becomes `unknown` after 10 minutes until its result is saved. A durable owner-scoped incident key prevents concurrent or repeated attempts without exposing another owner's approval status. A `blocked` attempt that changed nothing can be retried. The local adapter separately verifies service readiness, the restored deployment history, three persisted orders, and before/after telemetry; missing telemetry is unverified rather than treated as zero errors.
