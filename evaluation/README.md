# RootTrace evaluation

## Scenario set

`scenarios/` contains exactly 15 JSONL inputs and 15 matching `.expected.json` labels. Every expected file has a
scenario ID, description, source, dataset filename, expected layer, component ID, and causal diagnosis. Inputs are
synthetic or sanitized fixtures; they are not real-world accuracy evidence. The six `lab_*` scenarios cover the three
bounded Issue #20 microservices-lab fault injectors: service crash, injected latency, and SQLite connection-pool
exhaustion, with both Orders and Inventory as targets.

| Scenario ID | Expected layer | Expected component | Coverage |
| --- | --- | --- | --- |
| `aiops_adservice_memory_stress` | application | `adservice` | Derived/sanitized AIOps2025 memory-stress label; synthetic records |
| `aiops_recommendation_pod_failure` | application | `recommendationservice` | Derived/sanitized AIOps2025 pod-failure label; synthetic records |
| `database_corruption` | database | `splitwise-sqlite` | SQLite corruption |
| `lab_inventory_crash` | application | `inventory` | Issue #20 service crash |
| `lab_inventory_latency_timeout` | application | `inventory` | Issue #20 injected Inventory-hop latency |
| `lab_inventory_pool_exhaustion` | application | `inventory` | Issue #20 Inventory SQLite pool exhaustion |
| `lab_orders_crash` | application | `orders` | Issue #20 service crash |
| `lab_orders_latency_timeout` | application | `orders` | Issue #20 injected Orders-hop latency |
| `lab_orders_pool_exhaustion` | application | `orders` | Issue #20 Orders SQLite pool exhaustion |
| `redis_vm_cpu` | vm_guest_os | `vm-worker-08` | Host CPU pressure precedes Redis symptoms |
| `splitwise_concurrency_sqlite_lock` | application | `splitwise-api` | Synthetic write-concurrency fixture |
| `splitwise_vm_pressure` | vm_guest_os | `i-synthetic-vm-pressure` | Host resource pressure precedes SQLite symptoms |
| `splitwise_vm_pressure_db_failure` | vm_guest_os | `i-synthetic-vm-pressure` | Host pressure with database lock errors |
| `splitwise_write_concurrency` | application | `splitwise-api` | SQLite write-concurrency surge |
| `vm_disk_exhaustion` | vm_guest_os | `i-synthetic-disk-full` | Host disk exhaustion precedes write failure |

The evaluator validates count, unique IDs, one-to-one dataset/label references, valid JSONL, diagnosis fields, and
RootTrace record normalization before running. Both systems receive bytes from the same JSONL file; each result row
includes that file's SHA-256. Exact top-1 accuracy requires both layer and component to match. Provider failures and
missing responses remain in the denominator; `not_run` is reported separately and has no accuracy score. Cause text
is preserved for review but is not judged by brittle exact-string matching.

The `lab_*` and `aiops_*` logs do not name the fault, so neither system is handed the answer. The older `splitwise_*`
and `vm_disk_exhaustion` logs still contain server names such as `i-synthetic-vm-pressure`, which hint at it.

## Results

Two real rounds ran on 29 December 2026. Between them, one RootTrace mistake was fixed
([#90](https://github.com/Dhatri-V/RootTrace/pull/90)), and plain Gemini got the better prompt `v2`.

| Out of 15 | RootTrace, round 1 | RootTrace, round 2 | Gemini, round 1 (`v1`) | Gemini, round 2 (`v2`) |
| --- | --- | --- | --- | --- |
| Correct layer | 13 | 13 | 12 | 14 |
| Correct layer and exact component name (the planned score) | 9 | **13** | 5 | **7** |
| Correct layer and service, any form of its name (counted by hand) | 9 | **13** | 11 | **12** |
| Typical time per scenario (median) | 71 s | 76 s | 1 s | 1 s |

**These rounds do not show that RootTrace is more accurate than plain Gemini.** When any form of a service's name
counts, 13 against 12 is too close to call. RootTrace's gain is also partly expected, because round 1 is what revealed the mistake. On eight
new cases written before any result was seen, the fix went from 4 to 8 correct (see #90).

### Round 2, after the fix

The unedited files are [live-20261229-fixed.json](results/live-20261229-fixed.json) and
[live-20261229-fixed.csv](results/live-20261229-fixed.csv). The models were the same as in round 1. All 30 answers arrived.

- RootTrace got all four crash and latency scenarios right. In round 1 it got none of them.
- It was still wrong on `aiops_adservice_memory_stress` (blamed the VM) and `splitwise_write_concurrency` (blamed the
  database). It had the first one right in a separate run the same day, so answers vary between runs.
- Plain Gemini named the caller in both latency scenarios, and the database in `splitwise_write_concurrency`.
- Five of plain Gemini's answers had the right layer and service in another form: `aiops_adservice_memory_stress`,
  `aiops_recommendation_pod_failure`, `lab_inventory_crash`, `lab_orders_crash` and `lab_orders_pool_exhaustion`.
- RootTrace's slowest scenario took 7 minutes.

### Round 1, before the fix

Both sides used `gemini-3.1-flash-lite`; RootTrace's specialists used
`nvidia/nemotron-3.5-lightning:free`. The plain Gemini prompt was `v1`. All 30 answers arrived. The unedited files are
[live-20261229.json](results/live-20261229.json) and [live-20261229.csv](results/live-20261229.csv).

| | RootTrace | Plain Gemini |
| --- | --- | --- |
| Correct layer | 13 of 15 | 12 of 15 |
| Correct layer and exact component name (the planned score) | **9 of 15 (60%)** | **5 of 15 (33%)** |
| Correct layer and service, any form of its name (counted by hand afterwards) | 9 of 15 (60%) | 11 of 15 (73%) |
| Typical time per scenario (median) | 71 s | 1 s |

The planned score needs the exact name, and
the prompt never tells Gemini which form to use. Six of its answers had the right layer and service in another form, such as
`orders-1` or `orders-service` for `orders`: `aiops_adservice_memory_stress`, `aiops_recommendation_pod_failure`,
`lab_inventory_crash`, `lab_inventory_latency_timeout`, `lab_orders_crash` and `lab_orders_pool_exhaustion`.

What RootTrace got wrong:

- **It named the caller instead of the service that failed** in all four crash and latency scenarios (`lab_*_crash`,
  `lab_*_latency_timeout`). Its written cause did mention the right service. This was fixed before round 2.
- `aiops_adservice_memory_stress`: blamed the VM instead of the application.
- `splitwise_write_concurrency`: blamed the database instead of the application. Plain Gemini did the same.

Each round is one run of 15 synthetic scenarios, so small differences can be chance. The score measures only the named cause. It does not
measure what plain Gemini does not do: citing checked log lines, matching a deployment, or an approved and tested rollback.

## Gemini free-tier status and safety gate

Free access and quotas depend on the Google project behind the key, so check them again before each round. See Google's [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing).

The evaluator makes no provider calls by default. `--live-gemini` is blocked unless a local, ignored
`evaluation/gemini_free_tier_attestation.json` confirms all of the following, checked within the past 12 hours:

- The model matches `CLOUDRCA_GLM_MODEL`, and the configured API-key project has free-tier access to it.
- Paid billing is disabled for that project, so exhausted free quota fails instead of becoming paid usage.
- The key project was verified in AI Studio, and enough free requests remain for one round (99 with the default settings).

The evaluator also checks that RootTrace uses that same Gemini model through Google's API, and that the specialists use
a local model or an OpenRouter model ending in `:free`.

Start from [the attestation template](gemini_free_tier_attestation.example.json). Never put an API key in that file,
the repository, or a command line. The preflight is local-only and never probes the API. Missing, stale, paid, wrong
model, or insufficient-quota attestations are rejected before RootTrace or Gemini is run.

## Reproduce the comparison after no-cost access is verified

1. In Google AI Studio, inspect the exact API-key project, confirm the free-tier model is available, review its
   remaining request quota, and verify no paid billing account is attached. If any of those facts are unclear, stop.
2. Create the ignored attestation from the template with the verified model, `tier: "free"`,
   `paid_billing_enabled: false`, `key_project_verified: true`, `free_model_available: true`, remaining request count,
   and timezone-aware `checked_at`. Do not create it from assumptions.
3. Load the normal RootTrace settings (`set -a; source .env; set +a`). RootTrace keeps its usual retries and corrections,
   because they are part of the product. Only its fallback to another model is off, so both sides use the same model.
4. Run the pre-change baseline prompt and save a separate result:

   ```powershell
   uv run --extra dev python -m scripts.evaluate_vs_baseline --live-gemini --free-tier-attestation evaluation/gemini_free_tier_attestation.json --baseline-prompt-version v1 --label before
   ```

5. Run the same 15 scenario files with the causal prompt refinement and a separate result:

   ```powershell
   uv run --extra dev python -m scripts.evaluate_vs_baseline --live-gemini --free-tier-attestation evaluation/gemini_free_tier_attestation.json --baseline-prompt-version v2 --label after
   ```

   One round is planned at up to 99 Gemini requests: one report and up to three corrections for each incident, and one
   baseline request for each scenario. When a file holds several incidents, RootTrace's most confident report is its answer. Provider errors, such as a rate limit, are retried at most twice on both sides and can add to that. The
   exports keep the raw answers, model names, settings, file hashes, tokens and failures. Do not hand-edit them.

The plain Gemini adapter uses the same JSONL bytes and asks for one JSON diagnosis. Prompt `v1` is the original
single-line root-cause request. Prompt `v2` adds chronology and explicitly distinguishes initiating causes from
downstream symptoms, which is justified by the existing SQLite and microservices-lab scenarios. Both were
run once: the planned score went from 5 to 7.

## Deterministic regression scorecard

Run `uv run --extra dev python scripts/run_evaluation.py` for the existing CI-safe scripted scorecard. Those scripted
tests validate application wiring and evidence handling; they are not benchmark results and are never written to the
Gemini comparison exports.
