---
name: roottrace-evaluation
description: Prepare, run, validate, and publish reproducible RootTrace scenario evaluations against a plain LLM baseline while preserving provider failures and preventing unapproved paid API usage.
---

# RootTrace evaluation workflow

Use this skill when changing `scripts/evaluate_vs_baseline.py`, `evaluation/scenarios/`, evaluation exports, or `evaluation/README.md`.

## Source of truth

- Read Issue #34 and the active evaluation PR before changing benchmark behavior.
- Preserve existing work and branch state. Do not replace prior completed implementation without inspecting it.
- Keep exactly 15 labelled scenarios, including the microservices-lab fault cases. Each scenario must have one valid sibling `.expected.json` diagnosis. Never remove a scenario because a model answered it incorrectly.
- Validate scenario IDs, one-to-one expected files, diagnosis shape, and content hashes before running providers.
- Send byte-identical scenario input to RootTrace and the plain Gemini baseline. Keep prompt/version and model/configuration explicit.

## Quota and provider safeguards

- Never call Gemini until Dhatri explicitly approves the run and its quota. A lack of a budget means no live API calls.
- Before a live run, verify the configured account's actual free-tier eligibility, remaining quota, model availability, and that billing is disabled. Do not infer account eligibility from public documentation.
- Add a preflight that fails closed unless free-tier status is positively attested. Never activate billing, use paid resources, or fall back to another provider. Retry only provider errors, at most twice, and the same way for both systems.
- Do not print or commit keys, tokens, or secret environment values. Redact sensitive provider error detail.
- If quota or provider status cannot be verified, leave Gemini as `not_run` and state the blocker in the report.

## Result integrity

- Record each scenario and provider outcome, including correct, incorrect, provider failure, missing response, and not run. Do not drop failed rows.
- Preserve raw provider output as returned, plus timestamp, scenario/input/expected hashes, prompt version, model name/version, configuration, and safe error data.
- Generate JSON and CSV exports from actual runner results. Never fabricate measurements, infer scores from mocks, or edit measured results by hand.
- Calculate accuracy with a clearly stated denominator and keep provider failures/missing answers visible. Do not describe runtime configuration failures as model-quality errors.
- Publish before/after prompt or dataset scores only when both runs were actually executed with recorded configurations and raw outputs. Explain exactly what changed.

## Validation and publishing

- First run focused evaluator and scenario-validation tests, then the repository checks requested for the task:
  - `uv run pytest`
  - `uv run ruff check backend src scripts tests streamlit_app.py`
  - `uv run mypy backend/src src`
- Use the existing environment and dependencies; do not repeatedly reinstall or add paid services.
- Review `git diff --check`, generated exports, README tables, and the final branch diff. Preserve unrelated working-tree changes.
- Commit and push only validated, necessary changes when requested. Open/update the PR targeting `main` with `Closes #34`; do not merge it.
- Report measured results separately from unrun baselines and list the exact live steps still blocked on quota approval.
