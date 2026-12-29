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

## Current local-only result

Run: `issue34-local-only-20261229`, started 2026-12-29 UTC. No Gemini request was made. The machine had no RootTrace
provider configuration or local JCode/Qwen endpoint, so RootTrace returned the same genuine runtime-configuration
failure for all 15 inputs. This is a configuration failure result, not a model-quality score.

| System | Successful diagnoses | Provider failures | Missing responses | Not run | Failure-inclusive exact match | Answer-only accuracy |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| RootTrace local run | 0/15 | 15 | 0 | 0 | 0/15 (0%) | N/A (no answers) |
| Plain Gemini | 0/15 | 0 | 0 | 15 | N/A | N/A |

Each RootTrace failure reports that `CLOUDRCA_PROFILE`, `CLOUDRCA_DATA_DIR`, `CLOUDRCA_KNOWLEDGE_DIR`, and
`CLOUDRCA_JCODE_BINARY` are missing. No incorrect model answer was returned. Gemini is explicitly `Not run - API
quota not approved`; its absence is not scored as an error or as a correct answer.

| Scenario | RootTrace observed result | Gemini observed result |
| --- | --- | --- |
| `aiops_adservice_memory_stress` | Runtime configuration failure | Not run - API quota not approved |
| `aiops_recommendation_pod_failure` | Runtime configuration failure | Not run - API quota not approved |
| `database_corruption` | Runtime configuration failure | Not run - API quota not approved |
| `lab_inventory_crash` | Runtime configuration failure | Not run - API quota not approved |
| `lab_inventory_latency_timeout` | Runtime configuration failure | Not run - API quota not approved |
| `lab_inventory_pool_exhaustion` | Runtime configuration failure | Not run - API quota not approved |
| `lab_orders_crash` | Runtime configuration failure | Not run - API quota not approved |
| `lab_orders_latency_timeout` | Runtime configuration failure | Not run - API quota not approved |
| `lab_orders_pool_exhaustion` | Runtime configuration failure | Not run - API quota not approved |
| `redis_vm_cpu` | Runtime configuration failure | Not run - API quota not approved |
| `splitwise_concurrency_sqlite_lock` | Runtime configuration failure | Not run - API quota not approved |
| `splitwise_vm_pressure` | Runtime configuration failure | Not run - API quota not approved |
| `splitwise_vm_pressure_db_failure` | Runtime configuration failure | Not run - API quota not approved |
| `splitwise_write_concurrency` | Runtime configuration failure | Not run - API quota not approved |
| `vm_disk_exhaustion` | Runtime configuration failure | Not run - API quota not approved |

The raw result export contains timestamps, model/configuration fields with no key values, input hashes, every
scenario result, and raw structured outputs where a model responded:

- [JSON result](results/issue34-local-only-20261229.json)
- [CSV result](results/issue34-local-only-20261229.csv)

## Gemini free-tier status and safety gate

Google documents a Gemini API free tier with limited model availability and free token pricing for eligible
projects; its pricing page lists `gemini-3.8-flash` as free-tier available. Eligibility and quotas are project/account
specific, however. This environment had no `GEMINI_API_KEY` or Gemini provider configuration, and we did not sign
into the configured account. Therefore free-tier availability and remaining quota for the project associated with
RootTrace are **unverified**. We did not assume the account has free access. Check the selected project and its
model-specific limits in Google AI Studio; do not attach billing or enable paid access. See Google's
[Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing) and [free-tier eligibility guidance](https://discuss.ai.google.dev/t/gemini-api-free-tier-unavailable-on-multiple-newly-created-projects/201302).

The evaluator makes no provider calls by default. `--live-gemini` is blocked unless a local, ignored
`evaluation/gemini_free_tier_attestation.json` confirms all of the following, checked within the past 12 hours:

- The exact model is `gemini-3.8-flash` and the configured API-key project has free-tier access to it.
- Paid billing is disabled for that project, so exhausted free quota fails instead of becoming paid usage.
- The key project was verified in AI Studio, and at least 30 free requests remain for one 15-scenario round.
- RootTrace uses that same Gemini model through Google's Generative Language API; its Qwen provider is local.

Start from [the attestation template](gemini_free_tier_attestation.example.json). Never put an API key in that file,
the repository, or a command line. The preflight is local-only and never probes the API. Missing, stale, paid, wrong
model, or insufficient-quota attestations are rejected before RootTrace or Gemini is run.

## Reproduce the comparison after no-cost access is verified

1. In Google AI Studio, inspect the exact API-key project, confirm the free-tier model is available, review its
   remaining request quota, and verify no paid billing account is attached. If any of those facts are unclear, stop.
2. Create the ignored attestation from the template with the verified model, `tier: "free"`,
   `paid_billing_enabled: false`, `key_project_verified: true`, `free_model_available: true`, remaining request count,
   and timezone-aware `checked_at`. Do not create it from assumptions.
3. Configure RootTrace's main model as `gemini-3.8-flash`, set `GEMINI_API_KEY` only in the process environment, and
   keep Qwen on a local endpoint. The runner sets RootTrace fallback, retries, and repair attempts to zero and caps
   the pipeline at one incident per scenario. The plain Gemini baseline makes one request per scenario with no retry.
4. Run the pre-change baseline prompt and save a separate result:

   ```powershell
   uv run --extra dev python scripts/evaluate_vs_baseline.py --live-gemini --free-tier-attestation evaluation/gemini_free_tier_attestation.json --baseline-prompt-version v1 --label before
   ```

5. Run the same 15 scenario files with the causal prompt refinement and a separate result:

   ```powershell
   uv run --extra dev python scripts/evaluate_vs_baseline.py --live-gemini --free-tier-attestation evaluation/gemini_free_tier_attestation.json --baseline-prompt-version v2 --label after
   ```

   Each round requires at most 30 Gemini generation requests (15 RootTrace main-RCA calls and 15 plain baseline
   calls), for up to 60 across both rounds. No retries or fallback calls are made. The outputs preserve model names
   and provider-returned versions when supplied, raw result payloads, scenario/input/label hashes, configuration,
   status/failure details, token usage when supplied, and JSON/CSV
   exports. Add actual before/after scores to this README only from those generated exports; do not hand-edit results.

The plain Gemini adapter uses the same JSONL bytes and asks for one JSON diagnosis. Prompt `v1` is the original
single-line root-cause request. Prompt `v2` adds chronology and explicitly distinguishes initiating causes from
downstream symptoms, which is justified by the existing SQLite and microservices-lab scenarios. No live before/after
score exists yet, so the effect of that refinement is unknown.

## Deterministic regression scorecard

Run `uv run --extra dev python scripts/run_evaluation.py` for the existing CI-safe scripted scorecard. Those scripted
tests validate application wiring and evidence handling; they are not benchmark results and are never written to the
Gemini comparison exports.
