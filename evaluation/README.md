# Evaluation

## Known-fault comparison

`scenarios/` contains five labeled, synthetic JSONL datasets. Each `*.expected.json` names the expected faulty
component, layer, and cause. They exercise VM CPU pressure, VM disk exhaustion, application write concurrency,
database corruption, and Redis symptoms following VM CPU saturation. These are constructed examples, not real
incidents or evidence of real-world accuracy.

Run the production RootTrace pipeline and a Gemini baseline over every scenario:

```bash
.venv/bin/python -m scripts.evaluate_vs_baseline
```

The command prints a Markdown comparison table with the top-1 layer/component and per-field correctness, diagnosis
time, token counts where exposed by the provider, and failures. Missing configuration and model/API errors are
reported for every affected scenario rather than silently omitted. RootTrace's current report artifacts do not
expose token usage, so those cells are `N/A`. No Gemini request is made unless `GEMINI_API_KEY` is set. The baseline
model can be changed with `GEMINI_MODEL` or `--model`; RootTrace requires its usual Qwen specialist and main-RCA
provider configuration. The baseline spaces requests by six seconds by default (`--request-interval-seconds` can
change this) and retries HTTP 429 responses at most twice, honoring `Retry-After` when supplied and otherwise using
bounded exponential backoff. It never waits longer than 60 seconds for one retry. A depleted daily/project quota will still fail until it resets; rerun the comparison
after quota is available. The benchmark can incur provider charges when those credentials are configured.

The baseline is one Gemini request containing the raw JSONL and a request for JSON output. It does not call RootTrace,
specialist agents, routing logic, tools, or evidence checks. Its specific limitation is that no mechanism verifies
whether its layer/component choice is supported by log records; it may report an obvious downstream error as the
cause. RootTrace timings include its end-to-end pipeline while Gemini timings cover one API request, so compare them
as observed diagnosis latency, not equivalent compute budgets.

### Latest recorded results

The latest local invocation completed without provider configuration. No model diagnosis was attempted, so `Not run`
is not a miss and is not an accuracy result. Run the command above with both provider configurations to replace this
status with measured results; the script includes every scenario, including incorrect predictions and failures.

| Scenario | Expected top-1 layer / component | RootTrace | Gemini baseline |
| --- | --- | --- | --- |
| `redis_vm_cpu` | `vm_guest_os` / `vm-worker-08` | Not run (configuration absent) | Not run (`GEMINI_API_KEY` absent) |
| `splitwise_vm_pressure` | `vm_guest_os` / `i-synthetic-vm-pressure` | Not run (configuration absent) | Not run (`GEMINI_API_KEY` absent) |
| `splitwise_write_concurrency` | `application` / `splitwise-api` | Not run (configuration absent) | Not run (`GEMINI_API_KEY` absent) |
| `vm_disk_exhaustion` | `vm_guest_os` / `i-synthetic-disk-full` | Not run (configuration absent) | Not run (`GEMINI_API_KEY` absent) |
| `database_corruption` | `database` / `splitwise-sqlite` | Not run (configuration absent) | Not run (`GEMINI_API_KEY` absent) |

## Deterministic regression scorecard

Run the CI-safe scorecard with:

```bash
.venv/bin/python scripts/run_evaluation.py
```

It exercises deterministic normalization, routing, specialist orchestration, correlation, main-RCA validation, reporting,
API, and Streamlit-client regression tests, plus the production pipeline runner end to end. LLM responses in these tests
are scripted; this scorecard validates wiring and evidence checks, not model quality.
