# Evaluation

## Known-fault comparison

`scenarios/` contains 15 labeled JSONL datasets and one `*.expected.json` for each. All examples are synthetic and
must not be treated as evidence of real-world accuracy:

- Five existing constructed cases: VM CPU pressure, VM disk exhaustion, application write concurrency, database
  corruption, and Redis symptoms following VM CPU saturation.
- Ten collected runs of the local microservices lab: Orders/Inventory SQLite pool exhaustion, Orders/Inventory
  service crashes, and injected Orders-to-Inventory latency (750, 1500, and 3500 ms). The repeated pool-fault runs
  are separate collected windows of the same known fault, not independent fault types.

The lab application and safe fault controls are documented in
[`../examples/microservices-lab/README.md`](../examples/microservices-lab/README.md). Lab exports were collected
from the structured service logs using `scripts/collect_jsonl.py`; the exported records were checked by RootTrace's
normalizer. They are genuine local executions of a deliberately synthetic application, not production incidents.
The expected labels for those runs come from the specific fault command and the lab's documented underlying cause.

### Prior blocked attempt (2026-12-28)

The evaluation command was run across all 15 scenarios with provider credentials and RootTrace runtime settings
explicitly unset. It produced no model answers and made no provider requests. Each RootTrace job failed before model
invocation because `CLOUDRCA_PROFILE`, `CLOUDRCA_DATA_DIR`, `CLOUDRCA_KNOWLEDGE_DIR`, and
`CLOUDRCA_JCODE_BINARY` were not configured. Each Gemini baseline was skipped because `GEMINI_API_KEY` was absent.
These are setup failures, not model misses. Accuracy is **not measurable** (0 of 15 model outputs from either side).

The Gemini model name requested by the runner default is `gemini-2.5-flash`; it was **not invoked**. RootTrace's model
and version are **not configured**, so they cannot be reported. No paid or free-tier API quota was used. The scenario
failures observed were:

| Scenario | Expected layer / component | RootTrace attempt | Gemini attempt |
| --- | --- | --- | --- |
| `crash_inventory_first` | `application` / `inventory` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `crash_orders_first` | `application` / `orders` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `database_corruption` | `database` / `splitwise-sqlite` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `lab_pool_orders_check` | `application` / `orders` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `latency_inventory_1500` | `application` / `inventory` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `latency_inventory_750` | `application` / `inventory` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `latency_inventory_timeout` | `application` / `inventory` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `pool_inventory_first` | `application` / `inventory` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `pool_inventory_repeat` | `application` / `inventory` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `pool_orders_repeat` | `application` / `orders` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `pool_orders_short` | `application` / `orders` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `redis_vm_cpu` | `vm_guest_os` / `vm-worker-08` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `splitwise_vm_pressure` | `vm_guest_os` / `i-synthetic-vm-pressure` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `splitwise_write_concurrency` | `application` / `splitwise-api` | Blocked: runtime settings absent | Blocked: API key absent; no request |
| `vm_disk_exhaustion` | `vm_guest_os` / `i-synthetic-disk-full` | Blocked: runtime settings absent | Blocked: API key absent; no request |

This attempt does **not** satisfy the live accuracy comparison and reports no model results. The runner now checks
RootTrace runtime settings and credentials before starting any scenario and reports missing settings directly. It
cannot verify provider reachability or pricing without making model calls. Configure only providers/models with a
confirmed zero-cost path before running; never enable paid billing or fallback.

RootTrace settings are read from the process environment. The required settings are `CLOUDRCA_PROFILE`,
`CLOUDRCA_DATA_DIR`, `CLOUDRCA_KNOWLEDGE_DIR`, `CLOUDRCA_JCODE_BINARY`, `CLOUDRCA_QWEN_PROVIDER_PROFILE`,
`CLOUDRCA_QWEN_BASE_URL`, `CLOUDRCA_QWEN_MODEL`, `CLOUDRCA_GLM_PROVIDER_PROFILE`, `CLOUDRCA_GLM_BASE_URL`, and
`CLOUDRCA_GLM_MODEL`. If a remote provider needs a key, set its `*_API_KEY_ENV` setting to the key's environment
variable name and export that key itself. JCode must be installed and reachable, the routing config must exist, and
the configured endpoints/models must be usable. The checked-in `.env.example` selects local Ollama Qwen and the
OpenRouter `:free` main-RCA model; its OpenRouter credential should have a $0 credit limit. For Gemini, set
`GEMINI_API_KEY` (or configure `GEMINI_API_KEY_ENV` to name another environment variable) for an available
free-tier Gemini quota. The default model is `gemini-2.5-flash`.

From the repository root, copy `.env.example` to `.env`, edit the provider/model settings for the available
zero-cost runtime, then export it and run:

```bash
cp .env.example .env
# Edit .env; keep credentials only in this ignored file.
set -a; source .env; set +a
.venv/bin/uv run python scripts/evaluate_vs_baseline.py
```

The portable equivalent on another machine is to install Python 3.12/uv, run the README installation commands,
install JCode and the configured local model/service (or configure a confirmed free-tier OpenAI-compatible provider),
set the same environment variables in that machine's process environment, and run the evaluation command above.
Do not pass credentials as command-line arguments. The runner prints every scenario, including provider failures, and
returns a nonzero exit code if any scenario failed on either side. Each successful Gemini baseline call receives only
raw JSONL and asks for JSON, without RootTrace tools, specialist agents, routing logic, or evidence checks. Requests
are spaced by six seconds by default; 429 retries are bounded. RootTrace timings cover its end-to-end pipeline while
Gemini timings cover one request, so they are not equivalent compute budgets. RootTrace report artifacts do not
currently expose token counts.

### Reproducing the lab samples

Follow the service startup and log setup in the lab README. The collected faults used bounded four-second runs for
service crashes and pool exhaustion; injected latency used the Inventory target at 750, 1500, or 3500 ms. For example,
from `examples/microservices-lab/` with the services running and `DATABASE_POOL_FAULTS_ENABLED=true`:

```bash
start=$(date -u +%Y-%m-%dT%H:%M:%SZ)
../../.venv/bin/python scripts/faults/database_exhaustion.py --service orders --duration 4 --apply
# Send one or more POST /orders requests while the fault is active.
end=$(date -u +%Y-%m-%dT%H:%M:%SZ)
../../.venv/bin/python scripts/collect_jsonl.py \
  --logs logs/gateway.jsonl logs/orders.jsonl logs/inventory.jsonl \
  --scenario pool_orders_new_run --start "$start" --end "$end" \
  --window-seconds 10 --output ../../evaluation/scenarios/pool_orders_new_run.jsonl
```

Use the corresponding `service_crash.py` or `injected_latency.py` command documented in the lab README for other
fault types; configure Orders to send Inventory requests through the latency proxy before starting it. The scripts
are dry-run by default; `--apply` is required. Each newly added dataset needs a matching expected label based on the
fault actually applied, not a model response.

## Deterministic regression scorecard

Run the CI-safe scorecard with:

```bash
.venv/bin/uv run python scripts/run_evaluation.py
```

It exercises deterministic normalization, routing, specialist orchestration, correlation, main-RCA validation,
reporting, API, and Streamlit-client regression tests, plus the production pipeline runner end to end. LLM responses
in these tests are scripted; this scorecard validates wiring and evidence checks, not model quality.
