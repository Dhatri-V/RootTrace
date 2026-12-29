"""Run a reproducible RootTrace/Gemini comparison with a fail-closed Gemini quota preflight."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from cloudrca_backend.api import ArtifactKind
from cloudrca_backend.incident_grouping import GroupingConfig, IncidentGrouper
from cloudrca_backend.normalization import normalize_batch
from cloudrca_backend.pipeline import DEFINITIVE_LAYERS, build_production_pipeline, load_dataset_records
from cloudrca_backend.routing import load_routing_config, route_and_resolve

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCENARIOS = ROOT / "evaluation" / "scenarios"
DEFAULT_ROUTING = ROOT / "config" / "routing" / "aiops2025.yaml"
DEFAULT_MODEL = "gemini-3.8-flash"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
SCENARIO_COUNT = 15
RETRY_SETTINGS = (
    "CLOUDRCA_MAIN_RCA_MAX_RETRIES", "CLOUDRCA_MAIN_RCA_MAX_REPAIR_ATTEMPTS",
    "CLOUDRCA_SPECIALIST_MAX_RETRIES", "CLOUDRCA_SPECIALIST_MAX_REPAIR_ATTEMPTS",
)
MAX_ATTESTATION_AGE = timedelta(hours=12)
ScenarioStatus = Literal["success", "provider_failure", "missing_response", "not_run", "blocked"]


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    description: str
    dataset: Path
    input_sha256: str
    expected_sha256: str
    source: str
    expected_layer: str
    expected_component: str
    expected_cause: str


@dataclass(frozen=True)
class Diagnosis:
    status: ScenarioStatus
    layer: str | None = None
    component: str | None = None
    cause: str | None = None
    model: str | None = None
    elapsed_seconds: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    failure: str | None = None
    raw_output: Any = None


def load_scenarios(directory: Path = DEFAULT_SCENARIOS, *, expected_count: int | None = SCENARIO_COUNT) -> list[Scenario]:
    """Load one strict ground-truth file for every JSONL, rejecting unsafe or incomplete scenario packages."""
    root = directory.resolve()
    expected_paths = sorted(root.glob("*.expected.json"))
    datasets = sorted(root.glob("*.jsonl"))
    if expected_count is not None and len(expected_paths) != expected_count:
        raise ValueError(f"expected exactly {expected_count} labelled scenarios, found {len(expected_paths)}")
    if len(datasets) != len(expected_paths):
        raise ValueError(f"scenario dataset/label count differs: {len(datasets)} JSONL, {len(expected_paths)} expected files")
    scenarios: list[Scenario] = []
    ids: set[str] = set()
    referenced: set[Path] = set()
    for expected_path in expected_paths:
        try:
            expected_content = expected_path.read_bytes()
            expected = json.loads(expected_content)
        except (OSError, json.JSONDecodeError) as error:
            raise ValueError(f"{expected_path.name} is unreadable JSON: {type(error).__name__}") from None
        if not isinstance(expected, dict):
            raise ValueError(f"{expected_path.name} must contain a JSON object")
        scenario_id, description, dataset_name = expected.get("scenario_id"), expected.get("description"), expected.get("dataset")
        source, diagnosis = expected.get("source", "unspecified"), expected.get("expected")
        if not isinstance(scenario_id, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,79}", scenario_id):
            raise ValueError(f"{expected_path.name} has an invalid scenario_id")
        if scenario_id in ids or expected_path.name != f"{scenario_id}.expected.json":
            raise ValueError(f"duplicate or mismatched scenario id in {expected_path.name}")
        if expected.get("synthetic") is not True:
            raise ValueError(f"{expected_path.name} must explicitly identify its dataset as synthetic")
        if not isinstance(description, str) or not description.strip() or not isinstance(source, str) or not source.strip():
            raise ValueError(f"{expected_path.name} needs a non-empty description and source")
        if not isinstance(dataset_name, str) or Path(dataset_name).name != dataset_name or not dataset_name.endswith(".jsonl"):
            raise ValueError(f"{expected_path.name} has an unsafe dataset filename")
        dataset = (root / dataset_name).resolve()
        if dataset.parent != root or not dataset.is_file():
            raise ValueError(f"{expected_path.name} references a missing or unsafe dataset")
        if dataset in referenced:
            raise ValueError(f"more than one expected file references {dataset.name}")
        if not isinstance(diagnosis, dict):
            raise ValueError(f"{expected_path.name} is missing its expected diagnosis object")
        layer, component, cause = diagnosis.get("layer"), diagnosis.get("component_id"), diagnosis.get("cause")
        if layer not in {"application", "database", "vm_guest_os", "host_hypervisor"}:
            raise ValueError(f"{expected_path.name} has an unsupported expected layer")
        if not all(isinstance(value, str) and value.strip() for value in (component, cause)):
            raise ValueError(f"{expected_path.name} needs expected component_id and cause strings")
        content = dataset.read_bytes()
        if not content.strip():
            raise ValueError(f"{dataset.name} is empty")
        for line_number, line in enumerate(content.splitlines(), start=1):
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                raise ValueError(f"{dataset.name}:{line_number} is not valid JSON") from None
            if not isinstance(item, dict):
                raise ValueError(f"{dataset.name}:{line_number} must be a JSON object")
        ids.add(scenario_id)
        referenced.add(dataset)
        scenarios.append(Scenario(
            scenario_id, description, dataset, hashlib.sha256(content).hexdigest(),
            hashlib.sha256(expected_content).hexdigest(), source,
            str(layer), str(component), str(cause),
        ))
    orphaned = set(datasets) - referenced
    if orphaned:
        raise ValueError("unlabelled JSONL datasets: " + ", ".join(path.name for path in sorted(orphaned)))
    return scenarios


def _failure(status: ScenarioStatus, message: str, started: float, model: str | None = None) -> Diagnosis:
    return Diagnosis(status=status, elapsed_seconds=time.perf_counter() - started, failure=message, model=model)


def _local_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme in {"http", "https"} and parsed.hostname in {"localhost", "127.0.0.1", "::1"}


def _safe_provider_url(value: str) -> str | None:
    if not value:
        return None
    parsed = urlparse(value)
    host = parsed.hostname or ""
    if parsed.port is not None:
        host = f"{host}:{parsed.port}"
    return parsed._replace(netloc=host, query="", fragment="").geturl()


def _endpoint_problem(values: dict[str, str], live_model: str | None = None) -> str | None:
    """Why these provider settings may not be used, or None. Live runs allow Google's Gemini and free specialists only."""
    main_url, specialist_url = values.get("CLOUDRCA_GLM_BASE_URL", ""), values.get("CLOUDRCA_QWEN_BASE_URL", "")
    if live_model is None:
        remote = any(url and not _local_url(url) for url in (main_url, specialist_url))
        return "Remote provider endpoint blocked by local-only evaluation mode" if remote else None
    if urlparse(main_url).hostname != "generativelanguage.googleapis.com" or values.get("CLOUDRCA_GLM_MODEL") != live_model:
        return "RootTrace must use this Gemini model at Google's Generative Language API"
    free = urlparse(specialist_url).hostname == "openrouter.ai" and values.get("CLOUDRCA_QWEN_MODEL", "").endswith(":free")
    if specialist_url and not _local_url(specialist_url) and not free:
        return "specialists must use a local model or an OpenRouter model that ends with :free"
    return None


def count_incidents(scenario: Scenario) -> int:
    """How many incidents RootTrace splits this file into. Fixed rules only; no model is called."""
    routing = load_routing_config(Path(os.environ.get("CLOUDRCA_ROUTING_CONFIG") or DEFAULT_ROUTING))
    events = normalize_batch(load_dataset_records(scenario.dataset.name, scenario.dataset.read_bytes())).events
    routed = tuple(route_and_resolve(event, routing) for event in events)
    grouped = tuple(item for item in routed if item.routing.layer in DEFINITIVE_LAYERS)
    return len(IncidentGrouper(GroupingConfig()).group(grouped).incidents) if grouped else 0


def requests_needed(scenarios: Sequence[Scenario], environ: Mapping[str, str]) -> int:
    """Gemini requests planned for one round: a report plus its corrections per incident, one baseline per scenario."""
    per_report = 1 + int(environ.get("CLOUDRCA_MAIN_RCA_MAX_REPAIR_ATTEMPTS") or 3)
    return sum(map(count_incidents, scenarios)) * per_report + len(scenarios)


def _token_sum(usages: list[dict[str, Any]], name: str) -> int | None:
    counts = [usage[name] for usage in usages if type(usage.get(name)) is int]
    return sum(counts) if counts else None


def _confidence(report: dict[str, Any]) -> float:
    value = report.get("confidence")
    score = value.get("score") if isinstance(value, dict) else None
    return float(score) if isinstance(score, int | float) else 0.0


def run_roottrace(scenario: Scenario, environ: dict[str, str] | None = None, *, live_model: str | None = None) -> Diagnosis:
    """Run the pipeline with its normal retries and corrections. Remote models need ``live_model``, set after preflight."""
    started = time.perf_counter()
    values = dict(os.environ if environ is None else environ)
    model = values.get("CLOUDRCA_GLM_MODEL") or None
    problem = _endpoint_problem(values, live_model)
    if problem:
        return _failure("blocked", problem, started, model)
    values.setdefault("CLOUDRCA_ROUTING_CONFIG", str(DEFAULT_ROUTING))
    # Both sides must use the named model, so a quota error counts as a failure here instead of switching models.
    values["CLOUDRCA_MAIN_RCA_FALLBACK"] = "off"

    def loader(dataset_id: str) -> tuple[str, bytes] | None:
        if dataset_id == scenario.scenario_id:
            return scenario.dataset.name, scenario.dataset.read_bytes()
        return None

    try:
        result = build_production_pipeline(loader, values)({"dataset_id": scenario.scenario_id})
    except Exception as error:
        return _failure("provider_failure", f"RootTrace run failed ({type(error).__name__})", started, model)
    reports = [payload for kind, payload in result.artifacts if kind is ArtifactKind.REPORT and isinstance(payload, dict)]
    if not reports:
        incidents = [payload for kind, payload in result.artifacts if kind is ArtifactKind.INCIDENT and isinstance(payload, dict)]
        outcomes = sorted({str(item.get("analysis_outcome", "unknown")) for item in incidents})
        reason = result.error or f"no RCA report (job status: {result.status.value}; outcomes: {', '.join(outcomes) or 'none'})"
        status: ScenarioStatus = "provider_failure" if result.status.value == "failed" else "missing_response"
        return _failure(status, f"RootTrace: {reason}", started, model)

    # One file can hold several incidents. The answer is the report RootTrace is most sure of, never the one that fits.
    report = max(reports, key=_confidence)
    component = report.get("root_cause_component")
    component_id = component.get("component_id") if isinstance(component, dict) else None
    runtime_value = report.get("runtime")
    runtime: dict[str, Any] = runtime_value if isinstance(runtime_value, dict) else {}
    incidents = [payload for kind, payload in result.artifacts if kind is ArtifactKind.INCIDENT and isinstance(payload, dict)]
    # Tokens for the whole file, over every incident that was analyzed.
    usages = [usage for item in incidents if isinstance(usage := item.get("main_rca_usage"), dict)]
    return Diagnosis(
        status="success",
        layer=str(report["root_cause_layer"]) if report.get("root_cause_layer") is not None else None,
        component=str(component_id) if component_id is not None else None,
        cause=str(report.get("probable_root_cause")) if report.get("probable_root_cause") is not None else None,
        model=str(runtime.get("model") or model) if runtime.get("model") or model else None,
        elapsed_seconds=time.perf_counter() - started,
        input_tokens=_token_sum(usages, "input_tokens"),
        output_tokens=_token_sum(usages, "output_tokens"),
        raw_output=report,
    )


class MissingResponseError(ValueError):
    """A successful HTTP response did not contain a model answer."""


def _parse_gemini_response(payload: dict[str, Any]) -> tuple[str, str, str | None, int | None, int | None]:
    if not isinstance(payload, dict):
        raise ValueError("Gemini returned an invalid response")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise MissingResponseError("Gemini returned no candidate")
    content = candidates[0].get("content", {})
    parts = content.get("parts", []) if isinstance(content, dict) else []
    raw_text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
    if not raw_text.strip():
        raise MissingResponseError("Gemini returned an empty response")
    try:
        diagnosis = json.loads(raw_text)
    except (TypeError, json.JSONDecodeError) as error:
        raise ValueError("Gemini returned invalid JSON") from error
    if not isinstance(diagnosis, dict) or not isinstance(diagnosis.get("layer"), str) or not isinstance(diagnosis.get("component_id"), str):
        raise ValueError("Gemini response omitted the layer or component_id")
    usage = payload.get("usageMetadata", {})
    input_tokens = usage.get("promptTokenCount") if isinstance(usage, dict) else None
    output_tokens = usage.get("candidatesTokenCount") if isinstance(usage, dict) else None
    return (
        diagnosis["layer"], diagnosis["component_id"], diagnosis.get("cause") if isinstance(diagnosis.get("cause"), str) else None,
        input_tokens if type(input_tokens) is int else None, output_tokens if type(output_tokens) is int else None,
    )


BASELINE_PROMPTS: dict[str, str] = {
    "v1": (
        "Diagnose the most likely faulty component from these raw logs. Do not use tools or external context. "
        "Return only JSON with string fields layer, component_id, and cause. "
        "The layer must be one of database, vm_guest_os, host_hypervisor, or application.\n\n"
    ),
    "v2": (
        "Diagnose the underlying root cause from these raw logs. Use timestamp order and distinguish the initiating "
        "fault from downstream errors and components that only reported them. Choose one component supported by the "
        "provided evidence; do not infer outside facts. Return only JSON with string fields layer, component_id, and "
        "cause. The layer must be one of database, vm_guest_os, host_hypervisor, or application.\n\n"
    ),
}


# A used-up daily quota can ask for a wait of many hours; report that failure instead of hanging.
MAX_RATE_LIMIT_WAIT_SECONDS = 60.0
RETRYABLE_STATUS = {429, 500, 502, 503, 504}


def run_gemini_baseline(
    scenario: Scenario,
    api_key: str | None,
    model: str,
    timeout: float,
    *,
    prompt_version: str = "v1",
    retries: int = 2,
    retry_backoff_seconds: float = 15.0,
) -> Diagnosis:
    """Ask Gemini once per scenario. Only provider errors are retried, as they are for RootTrace."""
    started = time.perf_counter()
    if not api_key:
        return _failure("not_run", "GEMINI_API_KEY is not configured", started, model)
    prompt_prefix = BASELINE_PROMPTS[prompt_version]
    prompt = prompt_prefix + f"Raw JSONL logs:\n{scenario.dataset.read_text(encoding='utf-8')}"
    request = Request(
        GEMINI_URL.format(model=quote(model, safe="")),
        data=json.dumps({
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    for attempt in range(retries + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read())
            layer, component, cause, input_tokens, output_tokens = _parse_gemini_response(payload)
            break
        except HTTPError as error:
            delay = retry_backoff_seconds * (2**attempt)
            try:
                delay = float((error.headers.get("Retry-After") if error.headers else None) or delay)
            except ValueError:
                pass  # a date instead of seconds: keep the normal wait
            if error.code not in RETRYABLE_STATUS or attempt == retries or delay > MAX_RATE_LIMIT_WAIT_SECONDS:
                return _failure("provider_failure", f"Gemini API returned HTTP {error.code}", started, model)
            time.sleep(max(0.0, delay))
        except (URLError, TimeoutError, OSError):
            return _failure("provider_failure", "Gemini API request failed or timed out", started, model)
        except MissingResponseError as error:
            return _failure("missing_response", str(error), started, model)
        except (json.JSONDecodeError, ValueError) as error:
            return _failure("provider_failure", str(error), started, model)
    return Diagnosis(
        "success", layer, component, cause, str(payload.get("modelVersion") or model), time.perf_counter() - started,
        input_tokens, output_tokens, raw_output=payload,
    )


def validate_free_tier_attestation(path: Path, model: str, required_requests: int) -> dict[str, Any]:
    """Require fresh human-verified no-billing evidence before the live path can issue any Gemini request."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ValueError(f"free-tier attestation unavailable or invalid ({type(error).__name__})") from None
    if not isinstance(data, dict):
        raise ValueError("free-tier attestation must be a JSON object")
    if data.get("model") != model or data.get("tier") != "free" or data.get("paid_billing_enabled") is not False:
        raise ValueError("attestation must confirm this model uses the free tier and paid billing is disabled")
    if data.get("key_project_verified") is not True or data.get("free_model_available") is not True:
        raise ValueError("attestation must confirm the configured API key project and free model availability")
    remaining = data.get("requests_remaining")
    if type(remaining) is not int or remaining < required_requests:
        raise ValueError(f"attestation does not confirm at least {required_requests} free requests remain")
    try:
        checked_at = datetime.fromisoformat(str(data.get("checked_at")).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("attestation checked_at must be an ISO-8601 timestamp") from None
    if checked_at.tzinfo is None or datetime.now(UTC) - checked_at.astimezone(UTC) > MAX_ATTESTATION_AGE:
        raise ValueError("free-tier attestation is missing a timezone or is older than 12 hours")
    if checked_at.astimezone(UTC) > datetime.now(UTC) + timedelta(minutes=5):
        raise ValueError("free-tier attestation timestamp is in the future")
    return {"model": model, "tier": "free", "paid_billing_enabled": False, "requests_remaining": remaining, "checked_at": checked_at.isoformat()}


def _score(scenarios: list[Scenario], diagnoses: list[Diagnosis]) -> dict[str, object]:
    n = len(scenarios)
    layer_correct = sum(item.status == "success" and item.layer == scenario.expected_layer for scenario, item in zip(scenarios, diagnoses, strict=True))
    component_correct = sum(item.status == "success" and item.component == scenario.expected_component for scenario, item in zip(scenarios, diagnoses, strict=True))
    exact_correct = sum(
        item.status == "success" and item.layer == scenario.expected_layer and item.component == scenario.expected_component
        for scenario, item in zip(scenarios, diagnoses, strict=True)
    )
    counts = {status: sum(item.status == status for item in diagnoses) for status in ("success", "provider_failure", "missing_response", "not_run", "blocked")}
    measured = n - counts["not_run"] - counts["blocked"]
    answered = counts["success"]
    return {
        "scenario_count": n, "measured_count": measured, "answered_count": answered, "status_counts": counts,
        "layer_correct": layer_correct, "component_correct": component_correct, "exact_correct": exact_correct,
        "layer_accuracy": layer_correct / measured if measured else None,
        "component_accuracy": component_correct / measured if measured else None,
        "exact_accuracy": exact_correct / measured if measured else None,
        "answered_exact_accuracy": exact_correct / answered if answered else None,
    }


def _write_exports(output_dir: Path, label: str, payload: dict[str, Any], scenarios: list[Scenario]) -> tuple[Path, Path]:
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,40}", label):
        raise ValueError("run label must use only letters, numbers, underscore, or hyphen")
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path, csv_path = output_dir / f"{label}.json", output_dir / f"{label}.csv"
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    rows: list[dict[str, object]] = []
    for scenario, result in zip(scenarios, payload["roottrace_results"], strict=True):
        rows.append(_csv_row(scenario, "RootTrace", result))
    for scenario, result in zip(scenarios, payload["gemini_results"], strict=True):
        rows.append(_csv_row(scenario, "Gemini", result))
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    return json_path, csv_path


def _csv_row(scenario: Scenario, provider: str, result: dict[str, Any]) -> dict[str, object]:
    layer, component = result.get("layer"), result.get("component")
    success = result.get("status") == "success"
    return {
        "scenario_id": scenario.scenario_id, "input_sha256": scenario.input_sha256,
        "expected_sha256": scenario.expected_sha256, "provider": provider,
        "status": result.get("status"), "expected_layer": scenario.expected_layer, "expected_component": scenario.expected_component,
        "expected_cause": scenario.expected_cause, "predicted_layer": layer, "predicted_component": component,
        "predicted_cause": result.get("cause"),
        "layer_correct": success and layer == scenario.expected_layer,
        "component_correct": success and component == scenario.expected_component,
        "exact_correct": success and layer == scenario.expected_layer and component == scenario.expected_component,
        "model": result.get("model"), "input_tokens": result.get("input_tokens"), "output_tokens": result.get("output_tokens"),
        "elapsed_seconds": result.get("elapsed_seconds"), "failure": result.get("failure"),
    }


def _diagnosis_dict(diagnosis: Diagnosis) -> dict[str, Any]:
    return asdict(diagnosis)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=os.environ.get("GEMINI_MODEL") or os.environ.get("CLOUDRCA_GLM_MODEL") or DEFAULT_MODEL)
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--scenarios-dir", type=Path, default=DEFAULT_SCENARIOS)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "evaluation" / "results")
    parser.add_argument("--label", default="latest")
    parser.add_argument("--baseline-prompt-version", choices=tuple(BASELINE_PROMPTS), default="v1")
    parser.add_argument("--live-gemini", action="store_true", help="requires a fresh no-billing free-tier attestation")
    parser.add_argument("--preflight", action="store_true", help="check local free-tier evidence; never calls Gemini")
    parser.add_argument("--free-tier-attestation", type=Path, default=ROOT / "evaluation" / "gemini_free_tier_attestation.json")
    parser.add_argument("--manifest-only", action="store_true", help="validate scenarios/config without running RootTrace or Gemini")
    args = parser.parse_args(argv)
    scenarios = load_scenarios(args.scenarios_dir)
    needed = requests_needed(scenarios, os.environ)
    if args.preflight:
        try:
            preflight_attestation = validate_free_tier_attestation(args.free_tier_attestation, args.model, needed)
        except ValueError as error:
            print(f"BLOCKED: {error}")
            print(f"Required free-tier requests for one round: {needed}; Gemini requests made: 0")
            return 2
        print(f"Free-tier preflight passed for {preflight_attestation['model']}; estimated billable cost: USD 0.00")
        print(f"Attested free requests remaining: {preflight_attestation['requests_remaining']}; required this round: {needed}")
        return 0
    attestation: dict[str, Any] | None
    if args.live_gemini:
        try:
            attestation = validate_free_tier_attestation(args.free_tier_attestation, args.model, needed)
        except ValueError as error:
            parser.error(f"Gemini preflight blocked live calls: {error}")
        if os.environ.get("CLOUDRCA_GLM_API_KEY_ENV", "GEMINI_API_KEY") != "GEMINI_API_KEY" or not os.environ.get("GEMINI_API_KEY"):
            parser.error("Gemini preflight blocked live calls: RootTrace and baseline must use the configured GEMINI_API_KEY")
        problem = _endpoint_problem(dict(os.environ), args.model)
        if problem:
            parser.error(f"Gemini preflight blocked live calls: {problem}")
    else:
        attestation = None

    started = datetime.now(UTC)
    if args.manifest_only:
        roottrace_results = [Diagnosis("not_run", model=os.environ.get("CLOUDRCA_GLM_MODEL") or None, failure="manifest-only mode") for _ in scenarios]
    else:
        roottrace_results = [run_roottrace(scenario, live_model=args.model if args.live_gemini else None) for scenario in scenarios]
    if args.live_gemini:
        gemini_results = [
            run_gemini_baseline(scenario, os.environ.get("GEMINI_API_KEY"), args.model, args.timeout,
                                prompt_version=args.baseline_prompt_version)
            for scenario in scenarios
        ]
    else:
        gemini_results = [Diagnosis("not_run", model=args.model, failure="Not run - API quota not approved") for _ in scenarios]
    finished = datetime.now(UTC)
    roottrace_model = os.environ.get("CLOUDRCA_GLM_MODEL")
    payload: dict[str, Any] = {
        "schema_version": 1,
        "run": {"label": args.label, "started_at_utc": started.isoformat(), "finished_at_utc": finished.isoformat(),
                "scenario_count": len(scenarios), "live_gemini": args.live_gemini, "baseline_prompt_version": args.baseline_prompt_version,
                "attestation": attestation, "evaluator_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                "gemini_requests_planned": needed},
        "configuration": {
            "roottrace_model_configured": roottrace_model or None,
            "roottrace_provider_profile": os.environ.get("CLOUDRCA_GLM_PROVIDER_PROFILE") or None,
            "roottrace_provider_base_url": _safe_provider_url(os.environ.get("CLOUDRCA_GLM_BASE_URL", "")),
            "qwen_model_configured": os.environ.get("CLOUDRCA_QWEN_MODEL") or None,
            "qwen_provider_profile": os.environ.get("CLOUDRCA_QWEN_PROVIDER_PROFILE") or None,
            "qwen_provider_base_url": _safe_provider_url(os.environ.get("CLOUDRCA_QWEN_BASE_URL", "")),
            "routing_config": os.environ.get("CLOUDRCA_ROUTING_CONFIG") or str(DEFAULT_ROUTING),
            "fallback": "off",
            "retries_and_corrections": {name: os.environ.get(name) or "default" for name in RETRY_SETTINGS},
            "api_key_values_included": False,
        },
        "scenarios": [asdict(scenario) | {"dataset": scenario.dataset.name} for scenario in scenarios],
        "roottrace_results": [_diagnosis_dict(item) for item in roottrace_results],
        "gemini_results": [_diagnosis_dict(item) for item in gemini_results],
        "scores": {"roottrace": _score(scenarios, roottrace_results), "gemini": _score(scenarios, gemini_results)},
    }
    json_path, csv_path = _write_exports(args.output_dir, args.label, payload, scenarios)
    print(f"RootTrace: {payload['scores']['roottrace']}")
    print(f"Gemini: {payload['scores']['gemini']}")
    print(f"JSON: {json_path}\nCSV: {csv_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
