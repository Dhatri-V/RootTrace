# RootTrace Microservices Lab

A small API Gateway → Orders Service → Inventory Service application backed by one shared SQLite database. The services emit structured JSON logs with UTC timestamps, request IDs, and measured HTTP durations. The lab includes bounded local fault-injection scripts and a JSONL evidence collector; neither requires Docker.

## Architecture

- **API Gateway** (`gateway`, port `8080`) accepts `POST /orders` and forwards the request to Orders.
- **Orders Service** (`orders`, port `8001`) reserves stock through Inventory, then persists the order in SQLite. If persistence fails after a successful reservation, it asks Inventory to release the stock.
- **Inventory Service** (`inventory`, port `8002`) reads product stock and uses conditional SQLite updates for atomic reservations and releases.
- **SQLite** is a single file shared by Orders and Inventory. Each service process has its own bounded connection pool; the default pool size is 5, with a default acquisition timeout of 1 second.

All services expose `/healthz` and `/readyz`. The health route checks the process; readiness checks its dependencies. The local service middleware records JSON request-completion events and propagates `X-Request-ID` across service calls.

## Run locally on Windows

Prerequisite: Python 3.12. The lab has no PostgreSQL or other external database dependency. Open PowerShell in this directory and create the environment:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Open three PowerShell terminals in this directory. Start one service in each terminal; service startup creates `data\microservices_lab.sqlite3`, initializes its schema, and inserts sample products if they are absent. Use the same `DATABASE_PATH` in every terminal. Keep the Orders and Inventory pool settings identical if you later run a pool fault; their pools are separate.

**Terminal 1 — Inventory (port 8002):**

```powershell
$env:SERVICE_NAME = "inventory"
$env:DATABASE_PATH = Join-Path $PWD "data\microservices_lab.sqlite3"
.\.venv\Scripts\python.exe -m uvicorn inventory.app:app --host 127.0.0.1 --port 8002 --no-access-log
```

**Terminal 2 — Orders (port 8001):**

```powershell
$env:SERVICE_NAME = "orders"
$env:DATABASE_PATH = Join-Path $PWD "data\microservices_lab.sqlite3"
$env:INVENTORY_URL = "http://127.0.0.1:8002"
.\.venv\Scripts\python.exe -m uvicorn orders.app:app --host 127.0.0.1 --port 8001 --no-access-log
```

**Terminal 3 — Gateway (port 8080):**

```powershell
$env:SERVICE_NAME = "gateway"
$env:DATABASE_PATH = Join-Path $PWD "data\microservices_lab.sqlite3"
$env:ORDERS_URL = "http://127.0.0.1:8001"
.\.venv\Scripts\python.exe -m uvicorn gateway.app:app --host 127.0.0.1 --port 8080 --no-access-log
```

The application creates the database directory and initializes the schema on service startup. Seeding uses insert-if-absent behavior, so restarting a service does not reset product stock or existing orders.

Orders reserve inventory before saving. A successful reservation atomically decrements stock; insufficient stock is rejected without changing it.
The internal Inventory endpoint is `POST /inventory/{sku}/reserve` with a JSON body such as `{"quantity":2}`; it returns `404` for an unknown SKU and `409` when stock is insufficient.

## Submit an order

The seeded products are `widget-1` (10 units) and `gadget-2` (5 units). In PowerShell, send a successful request through the gateway:

```powershell
curl.exe -i -X POST http://localhost:8080/orders -H "Content-Type: application/json" -H "X-Request-ID: lab-demo-001" --data-raw '{"sku":"widget-1","quantity":2}'
```

It returns `201 Created` with an order ID and timestamp. The request ID appears in the Gateway, Orders, and Inventory logs. Each service prints JSON log lines to its terminal.

To produce an insufficient-stock error (`409 Conflict` and an Orders Service `ERROR` log):

```powershell
curl.exe -i -X POST http://localhost:8080/orders -H "Content-Type: application/json" --data-raw '{"sku":"widget-1","quantity":20}'
```

An unknown SKU returns `404 Not Found`. Health endpoints are available at `http://localhost:8080/healthz` and `/readyz` for the Gateway, and at `/healthz` and `/readyz` on the Orders and Inventory ports.

Stop each local service with `Ctrl+C`.

## Run focused tests

Install the pinned test dependency and run the lab tests from this directory:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe -m pytest tests
```

## Deploy, record and roll back

`scripts/deploy.py` runs a **commit** of the shop, not your unsaved files. It uses the current Python environment and works without AWS.

```bash
python scripts/deploy.py deploy            # run the latest commit (or name one: deploy <commit>)
python scripts/deploy.py rollback          # return to the previous working version
python scripts/deploy.py history           # print every change record
python scripts/deploy.py stop              # stop the shop and keep its data
```

Add `--port-offset 100` before the command to avoid ports that another shop is using. Each checkout of the repository runs one deployed shop, so deploying again replaces it even with a different offset. Everything is kept in `.deploy/`, which Git ignores. Only the code is replaced, so saved orders survive a deployment and a rollback. A rollback does not undo changes to the database structure.

Each deployment and rollback prints one JSON change record and adds it to `.deploy/changes.jsonl`:

| Field | Meaning |
|---|---|
| `service` | Always `microservices-lab` |
| `services_changed` | Which of `gateway`, `orders` and `inventory` the change affects |
| `version`, `commit`, `previous_commit` | What is running now, and what ran before |
| `author`, `summary`, `files_changed` | Who changed what |
| `deployed_at` | UTC time when the switch started |
| `action` | `deploy` or `rollback` |
| `restored_version`, `rolled_back_version` | Only on a rollback |
| `healthy` | Whether all three services started. It does not prove that orders work |

The command exits with 0 when the services start and 1 otherwise. A rollback never returns to a version that failed to start or was already rolled back.

When RootTrace checks a rollback, it sets `ROOTTRACE_EXPECT_ROLLBACK_VERSION` for the command. `deploy.py` validates that target while holding its deployment lock and exits without switching code if another deployment changed the target after RootTrace's safety check.

## Run it on AWS

One small server (`t4g.micro`) runs the three services. Their logs go to the CloudWatch log group `/roottrace-shop`, and the alarm `roottrace-shop-orders-failing` fires when three orders fail within a minute. Only your own address can open the shop, and there is no SSH.

You need the AWS CLI, Terraform and an AWS sign-in that may create these resources. From this directory:

```bash
aws/shop.sh up          # create it; Terraform shows the plan and asks first
aws/shop.sh deploy      # run the latest main
aws/shop.sh rollback    # return to the previous working version
aws/shop.sh history     # print every change record
aws/shop.sh watch       # start a RootTrace analysis by itself when orders fail
aws/shop.sh down        # delete everything, including saved orders
```

It costs money while it exists, so run `down` after the demo. `up` prints three `gh variable set` commands. Once those are set, `.github/workflows/shop.yml` tests and deploys every push to `main` that changes the shop, and each run's summary shows the change record. GitHub signs in with a short-lived identity, so no AWS key is stored, and its role can only run the deploy, rollback and history commands. Only commits on `main` can be deployed.

`watch` runs on the computer where RootTrace runs and needs Python 3.12. When the alarm fires, it reads the shop's logs from the five minutes before it, plus the server's CPU and memory, and starts one analysis in RootTrace (`ROOTTRACE_URL`, default `http://localhost:8000`). One alarm gives one analysis, even if the watcher restarts. It uses the role `roottrace-shop-read`, which can only read this alarm, these logs and metric values.

If your address changes, run `up` again. Set `ALLOWED_CIDR` to allow a different range, `AWS_PROFILE` for another sign-in (default `cloudrca-login`) and `AWS_REGION` for another region (default `ap-southeast-2`). If the account already has a GitHub identity provider, set `TF_VAR_create_github_provider=false`. The services do not start again after a server restart; run `deploy`.

## Safe local fault injection

The standard-library scripts in `scripts\faults\` are dry-run by default. They accept
`--duration` in whole seconds (default 15, maximum 120); a fault is only applied when
`--apply` is present. They bind or connect only to `127.0.0.1`. Stop the scripts with
`Ctrl+C` to trigger their cleanup early. These scripts target the local Windows services,
not the Docker Compose network.

### Service crash

- **What is injected:** The crash script starts the selected FastAPI service as its own child process, stops only that child for the requested duration, and restarts it during cleanup.
- **Known underlying cause:** The target downstream service (`inventory` on port `8002`) is terminated and unreachable on localhost, causing upstream calls from `orders` (and `gateway`) to fail connection attempts.
- **Reproduction commands:** First stop the target service in its regular terminal so port `8002` is free, then run a dry-run followed by `--apply` while sending order traffic to `gateway`:

```powershell
$env:DATABASE_PATH = Join-Path $PWD "data\microservices_lab.sqlite3"
.\.venv\Scripts\python.exe scripts\faults\service_crash.py --service inventory --port 8002 --duration 15 --database-path "$env:DATABASE_PATH"
.\.venv\Scripts\python.exe scripts\faults\service_crash.py --service inventory --port 8002 --duration 15 --database-path "$env:DATABASE_PATH" --apply
```

While the fault is active, submit an order through the gateway in another terminal:

```powershell
curl.exe -i -X POST http://localhost:8080/orders -H "Content-Type: application/json" -H "X-Request-ID: crash-001" --data-raw '{"sku":"widget-1","quantity":1}'
```

- **Expected observable symptoms:** Requests return `503 Service Unavailable` (`inventory service unavailable` / `orders service unavailable`). `orders.jsonl` records `ERROR` events `inventory_service_unavailable` and `inventory_reservation_outcome_unknown` with the `X-Request-ID`; `gateway.jsonl` records `upstream_status: 503` and `http_request_completed` (`503`). Exported JSONL contains `app.request_summary` (`error_5xx_count > 0`) and `app.error` records.
- **Collect evidence:** Capture `$start` and `$end` around traffic + fault execution (redirecting service logs as shown below) and run:

```powershell
.\.venv\Scripts\python.exe scripts\collect_jsonl.py --logs .\logs\gateway.jsonl .\logs\orders.jsonl .\logs\inventory.jsonl --scenario service-crash --start "$start" --end "$end" --window-seconds 30 --output .\exports\service-crash.jsonl
```

- **Restore healthy state:** Cleanup automatically starts a fresh script-managed instance, waits for `/healthz`, and prints its PID. To return to the 3-terminal setup, stop that printed PID (`Stop-Process -Id <PID>`) and restart Inventory in its terminal.

The supplied port must match the selected service (`gateway`: 8080, `orders`: 8001,
`inventory`: 8002). The target port must be free; the script refuses to interact with
a process already using it, so stop the selected service in its regular terminal first.
For Orders or Inventory, `--database-path` can select an existing or new SQLite file
inside the lab's `data\` directory (default: `data\microservices_lab.sqlite3`).
The script-managed service appends JSON logs to `logs\<service>.jsonl`.

### Injected latency

- **What is injected:** A temporary reverse proxy bound only to `127.0.0.1` that waits `--delay-ms` (1–5000 ms) per request before forwarding to the target service.
- **Known underlying cause:** Artificial network/proxy delay on the upstream path (`127.0.0.1:18082` -> `inventory:8002`, or `127.0.0.1:18081` -> `orders:8001`) inflates end-to-end request latency and, when `--delay-ms` exceeds the caller's HTTP timeout (`3000` ms in Orders, `5000` ms in Gateway), triggers upstream timeout failures.
- **Reproduction commands:** For a dry-run, omit `--apply`. To make the delay observable in service logs and RootTrace exports, point Orders at the proxy (`$env:INVENTORY_URL = "http://127.0.0.1:18082"` before starting Orders) and run the proxy in front of Inventory (`--delay-ms 3500` triggers Orders' 3 s upstream timeout; `--delay-ms 750` demonstrates elevated latency without timeouts):

```powershell
.\.venv\Scripts\python.exe scripts\faults\injected_latency.py --service inventory --target-port 8002 --listen-port 18082 --delay-ms 3500 --duration 20
.\.venv\Scripts\python.exe scripts\faults\injected_latency.py --service inventory --target-port 8002 --listen-port 18082 --delay-ms 3500 --duration 20 --apply
```

While the proxy runs, send traffic through the gateway from another terminal (or curl `http://127.0.0.1:18082` directly for client-side proxy timing):

```powershell
curl.exe -i -X POST http://localhost:8080/orders -H "Content-Type: application/json" -H "X-Request-ID: latency-001" --data-raw '{"sku":"widget-1","quantity":1}'
```

- **Expected observable symptoms:** `gateway.jsonl` and `orders.jsonl` record `duration_ms` >= 3000 ms while `inventory.jsonl` does not show high handler latency (isolating the delay to the hop before Inventory). With `--delay-ms 3500`, Orders times out after 3 s, logs `inventory_service_unavailable` (`ERROR`), and returns `503` (producing `app.request_summary` with elevated `p95_duration_ms`/`max_duration_ms` and `error_5xx_count > 0`, plus `app.error` for RootTrace).
- **Collect evidence:**

```powershell
.\.venv\Scripts\python.exe scripts\collect_jsonl.py --logs .\logs\gateway.jsonl .\logs\orders.jsonl .\logs\inventory.jsonl --scenario injected-latency --start "$start" --end "$end" --window-seconds 30 --output .\exports\injected-latency.jsonl
```

- **Restore healthy state:** The proxy closes automatically when `--duration` expires or on `Ctrl+C`. Restore `$env:INVENTORY_URL = "http://127.0.0.1:8002"` and restart Orders if you redirected it through the proxy port. The proxy accepts request bodies up to 1 MiB, forwards only to the selected service on localhost, and uses a threaded server so concurrent requests are delayed independently.

### SQLite connection-pool exhaustion

- **What is injected:** Occupies every connection in the target service (`orders` or `inventory`) process's bounded SQLite pool via `POST /_lab/database-pool-faults` without holding a SQLite writer lock or modifying rows.
- **Known underlying cause:** All `DATABASE_POOL_SIZE` connections (default `5`) in the target service's in-process `SQLiteConnectionPool` are checked out simultaneously, causing incoming DB operations to block for `DATABASE_POOL_ACQUIRE_TIMEOUT` (default `1` s) and raise `DatabasePoolExhausted`.
- **Reproduction commands:** Configure the target service before starting it (`DATABASE_POOL_FAULTS_ENABLED` is disabled by default):

```powershell
$env:DATABASE_POOL_FAULTS_ENABLED = "true"
$env:DATABASE_POOL_SIZE = "5"
$env:DATABASE_POOL_ACQUIRE_TIMEOUT = "1"
```

Keep the target service's `DATABASE_PATH` inside this lab's `data\` directory (default: `data\microservices_lab.sqlite3`). Run a dry-run, then apply the bounded fault while submitting order traffic to `gateway`:

```powershell
.\.venv\Scripts\python.exe scripts\faults\database_exhaustion.py --service orders --duration 15
.\.venv\Scripts\python.exe scripts\faults\database_exhaustion.py --service orders --duration 15 --apply
```

```powershell
curl.exe -i -X POST http://localhost:8080/orders -H "Content-Type: application/json" -H "X-Request-ID: pool-001" --data-raw '{"sku":"widget-1","quantity":1}'
```

- **Expected observable symptoms:** Database-backed routes on the target service block for ~1 s and return `503` (`/readyz` also returns `503`). `orders.jsonl` logs `database_pool_snapshot` (`db_pool_checked_out` = `db_pool_size`) and `order_persistence_failed` (`DatabasePoolExhausted`), and triggers compensation to release any reserved stock. Exported JSONL contains `app.pool_snapshot`, `app.error`, and `app.request_summary` (`error_5xx_count > 0`).
- **Collect evidence:**

```powershell
.\.venv\Scripts\python.exe scripts\collect_jsonl.py --logs .\logs\gateway.jsonl .\logs\orders.jsonl .\logs\inventory.jsonl --scenario sqlite-pool-exhaustion --start "$start" --end "$end" --window-seconds 30 --output .\exports\sqlite-pool-exhaustion.jsonl
```

- **Restore healthy state:** Cleanup automatically releases the leased connections (`DELETE /_lab/database-pool-faults/{fault_id}`) in `finally`, on `Ctrl+C`, or when `--duration` expires (and during service shutdown). Disable `DATABASE_POOL_FAULTS_ENABLED` if no longer needed. Only one pool fault can be active per service process; `--duration` is 1–120 s.

## Collect RootTrace JSONL evidence

The collector reads user-supplied service log files; it does not start services or
require Docker. First create clean append-only log files from the lab directory:

```powershell
New-Item -ItemType Directory -Force .\logs | Out-Null
foreach ($service in @("gateway", "orders", "inventory")) {
    [System.IO.File]::WriteAllText((Join-Path $PWD ("logs\" + $service + ".jsonl")), "")
}
```

In the three service terminals, keep the same environment variables and ports from
the local startup instructions, and append standard output to the matching file.
`--log-level critical` suppresses Uvicorn's plain-text startup messages; the lab's
structured application logs remain on standard output:

```powershell
# Inventory terminal
$env:SERVICE_NAME = "inventory"
$env:DATABASE_PATH = Join-Path $PWD "data\microservices_lab.sqlite3"
# Set these before startup when testing connection-pool exhaustion.
# $env:DATABASE_POOL_FAULTS_ENABLED = "true"
# $env:DATABASE_POOL_SIZE = "5"
# $env:DATABASE_POOL_ACQUIRE_TIMEOUT = "1"
& $env:ComSpec /c '.venv\Scripts\python.exe -m uvicorn inventory.app:app --host 127.0.0.1 --port 8002 --no-access-log --log-level critical >> logs\inventory.jsonl'
```

```powershell
# Orders terminal
$env:SERVICE_NAME = "orders"
$env:DATABASE_PATH = Join-Path $PWD "data\microservices_lab.sqlite3"
$env:INVENTORY_URL = "http://127.0.0.1:8002"
# Set these before startup when testing connection-pool exhaustion.
# $env:DATABASE_POOL_FAULTS_ENABLED = "true"
# $env:DATABASE_POOL_SIZE = "5"
# $env:DATABASE_POOL_ACQUIRE_TIMEOUT = "1"
& $env:ComSpec /c '.venv\Scripts\python.exe -m uvicorn orders.app:app --host 127.0.0.1 --port 8001 --no-access-log --log-level critical >> logs\orders.jsonl'
```

```powershell
# Gateway terminal
$env:SERVICE_NAME = "gateway"
$env:ORDERS_URL = "http://127.0.0.1:8001"
& $env:ComSpec /c '.venv\Scripts\python.exe -m uvicorn gateway.app:app --host 127.0.0.1 --port 8080 --no-access-log --log-level critical >> logs\gateway.jsonl'
```

In a coordinating PowerShell terminal, capture the UTC interval around the traffic and
fault scenario. Send requests before, during, and after the fault if you want the
export to retain healthy, fault, and recovery-period observations:

```powershell
$start = [DateTime]::UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'")
# Run requests and the selected fault scenario.
$end = [DateTime]::UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'")
```

For a service-crash run, stop that service's regular terminal first so its port is
free. The script-managed service writes its JSON application logs to standard output;
keep its plain-text control and Uvicorn diagnostics separate:

```powershell
$env:DATABASE_PATH = Join-Path $PWD "data\microservices_lab.sqlite3"
.\.venv\Scripts\python.exe scripts\faults\service_crash.py --service inventory --port 8002 --duration 15 --database-path "$env:DATABASE_PATH" --apply 2>> logs\fault-control.log
```

The restarted child remains running after the script exits. Its PID and cleanup
messages are in `fault-control.log`; do not pass that text file to the collector.

Generate one export for a single scenario and time range (the start is inclusive and
the end is exclusive). The collector creates the output directory and atomically
replaces the destination file:

```powershell
.\.venv\Scripts\python.exe scripts\collect_jsonl.py `
    --logs .\logs\gateway.jsonl .\logs\orders.jsonl .\logs\inventory.jsonl `
    --scenario sqlite-pool-exhaustion `
    --start "$start" `
    --end "$end" `
    --window-seconds 30 `
    --output .\exports\sqlite-pool-exhaustion.jsonl
```

The command reports counts for each emitted record type. Malformed JSON, blank lines,
missing required log fields, and non-JSON lines fail with file and line numbers; no
malformed line is silently discarded. Valid informational service events that are
not request summaries or errors are counted as ignored. Use the clean stdout log
files above rather than combining Uvicorn diagnostics into them.

The collector validates generated fields against the relevant RootTrace
`cloudrca_records.py` model constraints in its own code; it does not import the
RootTrace backend or add dependencies. The scenario appears in the `source` and
`log_group` metadata; error records also include source filename and line number.
`app.request_summary` records are grouped by service and fixed time buckets. Request
counts, observed 5xx counts, and write counts come from logged HTTP outcomes.
`p95_duration_ms` and `max_duration_ms` are included only when every request in that
summary group has an observed `duration_ms`; the collector never supplies artificial
latency. Status-derived `app.error` records are limited to HTTP 5xx responses, while
explicit application error logs are retained, including meaningful 4xx rejections.
Errors are marked `reported_by: application` unless a database-originated error was
actually reported as such. The pool fault produces actual `database_pool_snapshot`
logs from the service's bounded SQLite pool, which are converted to `app.pool_snapshot`;
the collector does not infer pool measurements from lock contention.

Host heartbeats are opt-in with `--include-host-snapshot`. A snapshot is emitted only
when the collector can read actual local measurements (CPU count, disk usage, and
load averages only on platforms that provide them) and the collection timestamp is
inside the selected time range. No memory measurements are fabricated. Since it is a
single current snapshot, it does not describe the whole fault interval.

The scenario name is metadata, not a phase classifier. The collector does not infer
root cause or label recovery: summaries retain the observed outcomes in each bucket,
and error records retain their observed timestamps and request context. Recovery is
only evidenced when successful requests appear in the supplied logs after failures.

### Upload and analyze with RootTrace

Start a configured RootTrace API first. The upload endpoint accepts `.json` or `.jsonl`
files up to 10 MiB. Upload the export and inspect its validation response:

```powershell
$api = "http://localhost:8000"
$exportPath = (Resolve-Path .\exports\sqlite-pool-exhaustion.jsonl).Path
$dataset = (& curl.exe -sS -F "file=@$exportPath" "$api/api/v1/datasets") | ConvertFrom-Json
$dataset
$dataset.validation
```

Only request analysis when `validation.valid` is `True`:

```powershell
if (-not $dataset.validation.valid) { throw "RootTrace rejected the dataset format." }
$job = Invoke-RestMethod -Method Post -Uri "$api/api/v1/datasets/$($dataset.dataset_id)/analysis"
while ($job.status -in @("queued", "running")) {
    Start-Sleep -Seconds 2
    $job = Invoke-RestMethod -Uri "$api/api/v1/analysis-jobs/$($job.job_id)"
}
$job
```

This submits asynchronous analysis; the API's configured JCode and model-provider
environment must be available for it to complete. These commands document the
integration workflow only; they do not claim that a live RootTrace analysis has been
run or succeeded.

### Live demo: no file upload

With RootTrace running, one command starts the three services, sends steady orders, and
watches their logs. Press Enter to exhaust the orders connection pool. The watcher sees
the errors, sends the last 60 seconds of logs, and starts the analysis by itself. From the
repository root:

```sh
.venv/bin/python examples/microservices-lab/scripts/live_demo.py
```

On Windows, use `.venv\Scripts\python.exe` instead. This starts a real analysis, so it uses
the configured model providers. To watch services you started yourself, run
`scripts/watch_live.py --logs <files>`; it starts at most one analysis per five minutes.
The computer name and home folder are removed before sending. Other personal data in your
logs is not, and the watcher does not name the fault, so the model gets no hint.

### Send logs continuously

`scripts/send_live.py` sends new log records to RootTrace every few seconds. RootTrace starts an
analysis by itself after 3 errors in a minute, at most once per five minutes for each app.

1. Add a key to your gitignored `.env`, for example `CLOUDRCA_INGEST_KEYS=shop:<16 or more random characters>`,
   and restart RootTrace.
2. Set the same key for the sender as `ROOTTRACE_API_KEY`, then run:

```sh
.venv/bin/python examples/microservices-lab/scripts/send_live.py --logs <service log files>
```

Sending the same records twice is safe: RootTrace keeps only one copy.

## Troubleshooting and limitations

- If a service cannot bind, check that its local port is free. The local service-crash
  and latency scripts reject ports that do not match the selected service.
- The latency proxy affects only clients that call its `--listen-port`; direct calls
  to the service do not pass through it.
- The database-pool fault control must be enabled in the target service's environment
  before startup. It is supported only by local Orders and Inventory processes, not
  the Gateway or the Compose-only service network.
- Database pool size is limited to 1–32 connections and the acquisition timeout to
  greater than zero and at most 30 seconds. SQLite still has its own 10-second
  busy timeout for cross-process writer contention; that is separate from pool
  exhaustion.
- The fault scripts have bounded lifetimes and clean up on normal completion and
  `Ctrl+C`, but abrupt termination of the Python process or machine is outside their
  cleanup guarantee. A service restart also releases its in-process leases.
- The collector requires non-empty, valid JSONL lines with the lab's structured log
  fields. Use separate files for each service and do not include plain-text terminal
  output. A selected time window only reports observations actually present in those
  files; it cannot establish a cause or fabricate recovery.
- The RootTrace API upload limit is 10 MiB. Narrow the selected time window if an
  export exceeds it. Host snapshots are optional and platform-dependent; no memory
  measurement is fabricated.

## Optional Docker Compose run

Docker is not required for local development. If available, Compose runs the same services with a shared named volume for the SQLite file:

```sh
docker compose up --build
```

The Gateway is available at `http://localhost:8080`. View the service logs with:

```sh
docker compose logs -f gateway orders inventory
```

Stop the Compose stack with `docker compose down`. Its SQLite volume is retained across restarts; remove it with `docker compose down -v`.
