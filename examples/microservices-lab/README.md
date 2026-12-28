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

## Safe local fault injection

The standard-library scripts in `scripts\faults\` are dry-run by default. They accept
`--duration` in whole seconds (default 15, maximum 120); a fault is only applied when
`--apply` is present. They bind or connect only to `127.0.0.1`. Stop the scripts with
`Ctrl+C` to trigger their cleanup early. These scripts target the local Windows services,
not the Docker Compose network.

### Service crash

The crash script starts the selected FastAPI service as its own child process, stops
only that child for the requested duration, and starts it again in cleanup:

```powershell
.\.venv\Scripts\python.exe scripts\faults\service_crash.py --service inventory --port 8002 --duration 15
.\.venv\Scripts\python.exe scripts\faults\service_crash.py --service inventory --port 8002 --duration 15 --apply
```

The supplied port must match the selected service (`gateway`: 8080, `orders`: 8001,
`inventory`: 8002). The target port must be free; the script refuses to interact with
a process already using it, so stop the selected service in its regular terminal first.
The script starts and then stops only its own child process. During the fault, calls
to that service fail and dependent requests can return `503`. Cleanup starts a fresh
script-managed instance, waits for `/healthz`, and leaves it running; its PID is
printed. For Orders or Inventory, keep the same lab `DATABASE_PATH` configured.
The script-managed service appends JSON logs to `logs\<service>.jsonl`.

For Orders or Inventory, `--database-path` can select an existing or new SQLite file
inside the lab's `data\` directory; paths outside that dedicated directory are rejected.
The default is `data\microservices_lab.sqlite3`. Orders and Gateway use their usual
local upstream URLs unless `INVENTORY_URL` or `ORDERS_URL` is set to another localhost URL.

### Injected latency

The latency script runs a temporary reverse proxy bound only to localhost. Requests
must be sent to the proxy port for the delay to be observable; it does not rewrite
service configuration or transparently redirect existing callers:

```powershell
.\.venv\Scripts\python.exe scripts\faults\injected_latency.py --service orders --target-port 8001 --listen-port 18081 --delay-ms 750 --duration 20 --apply
```

For a dry-run, omit `--apply`:

```powershell
.\.venv\Scripts\python.exe scripts\faults\injected_latency.py --service orders --target-port 8001 --listen-port 18081 --delay-ms 750 --duration 20
```

While it runs, send a request through the proxy from another terminal:

```powershell
curl.exe -i -X POST http://127.0.0.1:18081/orders -H "Content-Type: application/json" --data-raw '{"sku":"widget-1","quantity":1}'
```

Each proxied request incurs the configured delay (1–5000 ms); the proxy closes
automatically at the end of the duration or on `Ctrl+C`. Requests sent directly to the
service bypass the injected latency. The proxy accepts request bodies up to 1 MiB,
forwards only to the selected service on localhost, and uses a threaded server so
concurrent requests are delayed and forwarded independently. The target port must
match the selected service and the listening port must be free.

### SQLite connection-pool exhaustion

The pool fault applies only to Orders or Inventory and occupies every connection in
that service process's actual SQLite pool. It does not take a SQLite writer lock or
modify database rows. By default, each service pool has 5 connections and a 1-second
acquisition timeout. Configure the target service before starting it; the fault-control
API is disabled unless explicitly enabled:

```powershell
$env:DATABASE_POOL_FAULTS_ENABLED = "true"
$env:DATABASE_POOL_SIZE = "5"
$env:DATABASE_POOL_ACQUIRE_TIMEOUT = "1"
```

Keep the target service's `DATABASE_PATH` inside this lab's `data\` directory (the
default is `data\microservices_lab.sqlite3`). Then run a dry-run:

```powershell
.\.venv\Scripts\python.exe scripts\faults\database_exhaustion.py --service orders --duration 15
```

Apply the bounded fault with:

```powershell
.\.venv\Scripts\python.exe scripts\faults\database_exhaustion.py --service orders --duration 15 --apply
```

The script targets the local Orders service on port 8001; use `--service inventory`
to target Inventory on port 8002. `--duration` is 1–120 seconds. Once the service pool
is full, database-backed routes wait up to the configured acquisition timeout and
then return their existing `503` error response. Readiness may also return `503`.
Orders may reserve inventory before an Orders-pool failure; its compensation call
releases that stock. Actual pool snapshots are logged when the pool becomes full,
times out, or recovers.

Cleanup releases the service's leased connections in a `finally` path, on script
`Ctrl+C`, or automatically when the requested duration expires. The service also
releases outstanding leases during shutdown. Only one pool fault can be active per
service process. The script and control endpoint are localhost-only, opt-in, and reject
database paths outside this lab, including the main RootTrace database. This is
connection-pool exhaustion, not SQLite lock contention; other service processes use
their own independent pools.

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
& $env:ComSpec /c '.venv\Scripts\python.exe scripts\faults\service_crash.py --service inventory --port 8002 --duration 15 --apply >> logs\inventory.jsonl 2>> logs\fault-control.log'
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
