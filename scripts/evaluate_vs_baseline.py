"""Compare production RootTrace with a single-prompt Gemini raw-log baseline."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from cloudrca_backend.api import ArtifactKind
from cloudrca_backend.main_rca_agent import load_main_rca_runtime_config
from cloudrca_backend.pipeline import build_production_pipeline
from cloudrca_backend.settings import SettingsError, load_settings
from cloudrca_backend.specialist_runtime import load_specialist_runtime_config

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SCENARIOS = ROOT / "evaluation" / "scenarios"
DEFAULT_ROUTING = ROOT / "config" / "routing" / "aiops2025.yaml"
GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


@dataclass(frozen=True)
class Scenario:
    name: str
    description: str
    dataset: Path
    expected_layer: str
    expected_component: str
    expected_cause: str


@dataclass(frozen=True)
class Diagnosis:
    layer: str | None = None
    component: str | None = None
    elapsed_seconds: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    failure: str | None = None


def load_scenarios(directory: Path = DEFAULT_SCENARIOS) -> list[Scenario]:
    scenarios: list[Scenario] = []
    for expected_path in sorted(directory.glob("*.expected.json")):
        expected = json.loads(expected_path.read_text(encoding="utf-8"))
        diagnosis = expected["expected"]
        dataset = directory / expected["dataset"]
        if not dataset.is_file():
            raise ValueError(f"{expected_path.name} references a missing dataset")
        scenarios.append(
            Scenario(
                name=str(expected["scenario_id"]),
                description=str(expected["description"]),
                dataset=dataset,
                expected_layer=str(diagnosis["layer"]),
                expected_component=str(diagnosis["component_id"]),
                expected_cause=str(diagnosis["cause"]),
            )
        )
    if not scenarios:
        raise ValueError(f"No *.expected.json scenarios found in {directory}")
    return scenarios


def _failure(message: str, started: float) -> Diagnosis:
    return Diagnosis(elapsed_seconds=time.perf_counter() - started, failure=message)


def roottrace_configuration_error(environ: Mapping[str, str]) -> str | None:
    """Validate local runtime settings without making provider requests."""
    try:
        settings = load_settings(environ)
        load_specialist_runtime_config(settings, environ)
        load_main_rca_runtime_config(settings, environ)
        if shutil.which(settings.jcode_binary) is None:
            return f"JCode executable not found: {settings.jcode_binary}. Install JCode or set CLOUDRCA_JCODE_BINARY."
        routing_config = Path(environ.get("CLOUDRCA_ROUTING_CONFIG", str(DEFAULT_ROUTING))).expanduser()
        if not routing_config.is_file():
            return f"Routing configuration not found: {routing_config}. Set CLOUDRCA_ROUTING_CONFIG to a valid file."
    except SettingsError as exc:
        return str(exc)
    return None


def run_roottrace(scenario: Scenario, environ: dict[str, str] | None = None) -> Diagnosis:
    started = time.perf_counter()
    values = dict(os.environ if environ is None else environ)
    values.setdefault("CLOUDRCA_ROUTING_CONFIG", str(DEFAULT_ROUTING))

    def loader(dataset_id: str) -> tuple[str, bytes] | None:
        if dataset_id == scenario.name:
            return scenario.dataset.name, scenario.dataset.read_bytes()
        return None

    try:
        result = build_production_pipeline(loader, values)({"dataset_id": scenario.name})
    except (SettingsError, FileNotFoundError) as exc:
        return _failure(f"RootTrace configuration/runtime unavailable: {exc}", started)
    except Exception as exc:
        return _failure(f"RootTrace pipeline failed ({type(exc).__name__})", started)
    reports = [payload for kind, payload in result.artifacts if kind is ArtifactKind.REPORT]
    if not reports:
        incidents = [payload for kind, payload in result.artifacts if kind is ArtifactKind.INCIDENT]
        outcomes = sorted({str(item.get("analysis_outcome", "unknown")) for item in incidents})
        reason = f"no RCA report (job status: {result.status.value}; outcomes: {', '.join(outcomes) or 'none'})"
        if result.error:
            reason += f"; {result.error}"
        return _failure(f"RootTrace provider/pipeline failure: {reason}", started)

    report = reports[0]
    component = report.get("root_cause_component")
    component_id = component.get("component_id") if isinstance(component, dict) else None
    return Diagnosis(
        layer=str(report["root_cause_layer"]),
        component=str(component_id) if component_id is not None else None,
        elapsed_seconds=time.perf_counter() - started,
    )


def _parse_gemini_response(payload: dict[str, Any]) -> tuple[str, str, int | None, int | None]:
    if not isinstance(payload, dict):
        raise ValueError("Gemini returned an invalid response")
    candidates = payload.get("candidates")
    if not isinstance(candidates, list) or not candidates or not isinstance(candidates[0], dict):
        raise ValueError("Gemini returned no candidate")
    content = candidates[0].get("content", {})
    parts = content.get("parts", []) if isinstance(content, dict) else []
    text = "".join(part.get("text", "") for part in parts if isinstance(part, dict))
    try:
        diagnosis = json.loads(text)
    except (TypeError, json.JSONDecodeError) as exc:
        raise ValueError("Gemini returned invalid JSON") from exc
    if not isinstance(diagnosis, dict) or not isinstance(diagnosis.get("layer"), str) or not isinstance(diagnosis.get("component_id"), str):
        raise ValueError("Gemini response omitted the layer or component_id")
    usage = payload.get("usageMetadata", {})
    input_tokens = usage.get("promptTokenCount") if isinstance(usage, dict) else None
    output_tokens = usage.get("candidatesTokenCount") if isinstance(usage, dict) else None
    return (
        diagnosis["layer"],
        diagnosis["component_id"],
        input_tokens if type(input_tokens) is int else None,
        output_tokens if type(output_tokens) is int else None,
    )


# A used-up daily quota can ask for a wait of many hours; report that failure instead of hanging.
MAX_RATE_LIMIT_WAIT_SECONDS = 60.0


def run_gemini_baseline(
    scenario: Scenario,
    api_key: str | None,
    model: str,
    timeout: float,
    *,
    api_key_env: str = "GEMINI_API_KEY",
    rate_limit_retries: int = 2,
    retry_backoff_seconds: float = 15.0,
) -> Diagnosis:
    started = time.perf_counter()
    if not api_key:
        return _failure(f"{api_key_env} is not configured", started)
    prompt = (
        "Diagnose the most likely faulty component from these raw logs. Do not use tools or external context. "
        "Return only JSON with string fields layer, component_id, and cause. "
        "The layer must be one of database, vm_guest_os, host_hypervisor, or application.\n\n"
        f"Raw JSONL logs:\n{scenario.dataset.read_text(encoding='utf-8')}"
    )
    url = GEMINI_URL.format(model=quote(model, safe=""))
    request = Request(
        url,
        data=json.dumps(
            {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json"},
            }
        ).encode("utf-8"),
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        method="POST",
    )
    for attempt in range(rate_limit_retries + 1):
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read())
            layer, component, input_tokens, output_tokens = _parse_gemini_response(payload)
        except HTTPError as exc:
            if exc.code != 429 or attempt == rate_limit_retries:
                return _failure(f"Gemini API returned HTTP {exc.code}", started)
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            try:
                delay = float(retry_after) if retry_after is not None else retry_backoff_seconds * (2**attempt)
            except ValueError:
                delay = retry_backoff_seconds * (2**attempt)
            if delay > MAX_RATE_LIMIT_WAIT_SECONDS:
                return _failure("Gemini API returned HTTP 429", started)
            time.sleep(max(0.0, delay))
            continue
        except (URLError, TimeoutError, OSError):
            return _failure("Gemini API request failed or timed out", started)
        except (json.JSONDecodeError, ValueError):
            return _failure("Gemini response could not be parsed", started)
        return Diagnosis(layer, component, time.perf_counter() - started, input_tokens, output_tokens)
    return _failure("Gemini API returned HTTP 429", started)


def run_gemini_baselines(
    scenarios: list[Scenario],
    api_key: str | None,
    model: str,
    timeout: float,
    request_interval_seconds: float,
    *,
    api_key_env: str = "GEMINI_API_KEY",
) -> list[Diagnosis]:
    results: list[Diagnosis] = []
    for index, scenario in enumerate(scenarios):
        if api_key and index and request_interval_seconds > 0:
            time.sleep(request_interval_seconds)
        results.append(run_gemini_baseline(scenario, api_key, model, timeout, api_key_env=api_key_env))
    return results


def _prediction(diagnosis: Diagnosis, scenario: Scenario) -> str:
    if diagnosis.failure:
        return "—"
    layer = "✓" if diagnosis.layer == scenario.expected_layer else "✗"
    component = "✓" if diagnosis.component == scenario.expected_component else "✗"
    return f"{diagnosis.layer or '—'} / {diagnosis.component or '—'} ({layer}/{component})"


def _tokens(diagnosis: Diagnosis) -> str:
    if diagnosis.input_tokens is None and diagnosis.output_tokens is None:
        return "N/A"
    input_count = str(diagnosis.input_tokens) if diagnosis.input_tokens is not None else "N/A"
    output_count = str(diagnosis.output_tokens) if diagnosis.output_tokens is not None else "N/A"
    return f"{input_count}/{output_count}"


def render_table(
    scenarios: list[Scenario], roottrace: list[Diagnosis], baseline: list[Diagnosis]
) -> str:
    headers = (
        "Scenario",
        "Expected layer / component",
        "RootTrace top-1 (layer/component)",
        "RootTrace seconds",
        "RootTrace tokens (in/out)",
        "RootTrace failure",
        "Gemini baseline top-1 (layer/component)",
        "Gemini seconds",
        "Gemini tokens (in/out)",
        "Gemini failure",
    )
    rows = ["| " + " | ".join(headers) + " |", "| " + " | ".join("---" for _ in headers) + " |"]
    for scenario, root_result, gemini_result in zip(scenarios, roottrace, baseline, strict=True):
        expected = f"{scenario.expected_layer} / {scenario.expected_component}"
        values = (
            scenario.name,
            expected,
            _prediction(root_result, scenario),
            f"{root_result.elapsed_seconds:.2f}",
            _tokens(root_result),
            root_result.failure or "—",
            _prediction(gemini_result, scenario),
            f"{gemini_result.elapsed_seconds:.2f}",
            _tokens(gemini_result),
            gemini_result.failure or "—",
        )
        rows.append("| " + " | ".join(value.replace("|", "\\|").replace("\n", " ") for value in values) + " |")
    return "\n".join(rows)


def main(argv: list[str] | None = None, environ: Mapping[str, str] | None = None) -> int:
    values = dict(os.environ if environ is None else environ)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gemini-model", "--model", dest="model", default=values.get("GEMINI_MODEL", "gemini-2.5-flash"))
    parser.add_argument(
        "--gemini-api-key-env",
        default=values.get("GEMINI_API_KEY_ENV", "GEMINI_API_KEY"),
        help="environment variable containing the Gemini key (default: GEMINI_API_KEY)",
    )
    parser.add_argument("--timeout", type=float, default=120.0)
    parser.add_argument("--scenarios-dir", type=Path, default=DEFAULT_SCENARIOS)
    parser.add_argument("--request-interval-seconds", type=float, default=6.0)
    args = parser.parse_args(argv)
    scenarios = load_scenarios(args.scenarios_dir)
    roottrace_error = roottrace_configuration_error(values)
    roottrace = (
        [Diagnosis(failure=f"RootTrace configuration unavailable: {roottrace_error}") for _ in scenarios]
        if roottrace_error
        else [run_roottrace(scenario, values) for scenario in scenarios]
    )
    api_key = values.get(args.gemini_api_key_env)
    baseline = run_gemini_baselines(
        scenarios,
        api_key,
        args.model,
        args.timeout,
        args.request_interval_seconds,
        api_key_env=args.gemini_api_key_env,
    )
    print(render_table(scenarios, roottrace, baseline))
    return 1 if any(item.failure for item in (*roottrace, *baseline)) else 0


if __name__ == "__main__":
    raise SystemExit(main())
