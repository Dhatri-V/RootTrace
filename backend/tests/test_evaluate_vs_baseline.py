from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from urllib.error import HTTPError

from cloudrca_backend.normalization import normalize_file

from scripts import evaluate_vs_baseline as evaluation


def test_scenario_files_have_known_fault_labels() -> None:
    scenarios = evaluation.load_scenarios()

    assert len(scenarios) == 15
    assert len(list(evaluation.DEFAULT_SCENARIOS.glob("*.expected.json"))) == 15
    for scenario in scenarios:
        expected = json.loads(scenario.dataset.with_suffix(".expected.json").read_text(encoding="utf-8"))
        assert expected["synthetic"] is True
        assert scenario.dataset.is_file()
        batch = normalize_file(scenario.dataset)
        assert batch.statistics.accepted > 0
        assert not batch.rejected
        assert scenario.expected_layer in {"database", "vm_guest_os", "host_hypervisor", "application"}
        assert scenario.expected_component
        assert scenario.expected_cause
        if expected.get("provenance") == "microservices-lab":
            records = [json.loads(line) for line in scenario.dataset.read_text(encoding="utf-8").splitlines()]
            assert records and all(record.get("source", "").startswith("synthetic-lab:") for record in records)
        else:
            assert "SYNTHETIC:" in scenario.dataset.read_text(encoding="utf-8")


def test_gemini_baseline_uses_one_prompt_and_reports_token_usage(monkeypatch: Any) -> None:
    scenario = evaluation.load_scenarios()[0]
    answer = {"layer": scenario.expected_layer, "component_id": scenario.expected_component, "cause": "synthetic cause"}
    response_data = {
        "candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}],
        "usageMetadata": {"promptTokenCount": 123, "candidatesTokenCount": 17},
    }
    requests: list[Any] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(response_data).encode()

    def fake_urlopen(request: Any, timeout: float) -> Response:
        requests.append(request)
        assert timeout == 10
        return Response()

    monkeypatch.setattr(evaluation, "urlopen", fake_urlopen)
    result = evaluation.run_gemini_baseline(scenario, "test-key", "gemini-test", 10)

    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].get_header("X-goog-api-key") == "test-key"
    assert "test-key" not in requests[0].full_url
    prompt = json.loads(requests[0].data)["contents"][0]["parts"][0]["text"]
    assert scenario.dataset.read_text(encoding="utf-8") in prompt
    assert "evidence ID" not in prompt and "specialist" not in prompt
    assert (result.layer, result.component) == (scenario.expected_layer, scenario.expected_component)
    assert (result.input_tokens, result.output_tokens) == (123, 17)
    assert result.failure is None


def test_gemini_without_credentials_records_failure_without_request(monkeypatch: Any) -> None:
    def unexpected_request(*_: object, **__: object) -> None:
        raise AssertionError("request should not be made without credentials")

    monkeypatch.setattr(evaluation, "urlopen", unexpected_request)
    result = evaluation.run_gemini_baseline(evaluation.load_scenarios()[0], None, "gemini-test", 1)

    assert result.failure == "GEMINI_API_KEY is not configured"
    assert result.input_tokens is None and result.output_tokens is None


def test_roottrace_configuration_error_names_missing_runtime_settings() -> None:
    error = evaluation.roottrace_configuration_error({})

    assert error is not None
    assert "CLOUDRCA_PROFILE" in error
    assert "CLOUDRCA_JCODE_BINARY" in error


def test_roottrace_configuration_error_reports_missing_jcode(monkeypatch: Any) -> None:
    environ = {
        "CLOUDRCA_PROFILE": "development",
        "CLOUDRCA_DATA_DIR": "./data",
        "CLOUDRCA_KNOWLEDGE_DIR": "./knowledge",
        "CLOUDRCA_JCODE_BINARY": "jcode",
        "CLOUDRCA_QWEN_PROVIDER_PROFILE": "cloudrca-qwen",
        "CLOUDRCA_QWEN_BASE_URL": "http://localhost:11434/v1",
        "CLOUDRCA_QWEN_MODEL": "qwen3",
        "CLOUDRCA_GLM_PROVIDER_PROFILE": "cloudrca-openrouter",
        "CLOUDRCA_GLM_BASE_URL": "https://openrouter.ai/api/v1",
        "CLOUDRCA_GLM_MODEL": "provider-free-model",
        "CLOUDRCA_GLM_API_KEY_ENV": "OPENROUTER_API_KEY",
        "OPENROUTER_API_KEY": "test-key",
    }
    monkeypatch.setattr(evaluation.shutil, "which", lambda _: None)

    error = evaluation.roottrace_configuration_error(environ)

    assert error == "JCode executable not found: jcode. Install JCode or set CLOUDRCA_JCODE_BINARY."


def test_roottrace_configuration_error_names_missing_provider_credential(monkeypatch: Any) -> None:
    environ = {
        "CLOUDRCA_PROFILE": "development",
        "CLOUDRCA_DATA_DIR": "./data",
        "CLOUDRCA_KNOWLEDGE_DIR": "./knowledge",
        "CLOUDRCA_JCODE_BINARY": "jcode",
        "CLOUDRCA_QWEN_PROVIDER_PROFILE": "cloudrca-qwen",
        "CLOUDRCA_QWEN_BASE_URL": "http://localhost:11434/v1",
        "CLOUDRCA_QWEN_MODEL": "qwen3",
        "CLOUDRCA_GLM_PROVIDER_PROFILE": "cloudrca-openrouter",
        "CLOUDRCA_GLM_BASE_URL": "https://openrouter.ai/api/v1",
        "CLOUDRCA_GLM_MODEL": "provider-free-model",
        "CLOUDRCA_GLM_API_KEY_ENV": "OPENROUTER_API_KEY",
    }
    monkeypatch.setattr(evaluation.shutil, "which", lambda _: "/usr/bin/jcode")

    error = evaluation.roottrace_configuration_error(environ)

    assert error == "Missing provider credential environment variable: OPENROUTER_API_KEY"


def test_roottrace_provider_failure_is_reported_without_claiming_a_prediction(monkeypatch: Any) -> None:
    failed_result = SimpleNamespace(
        artifacts=[(evaluation.ArtifactKind.INCIDENT, {"analysis_outcome": "specialist_failed"})],
        status=SimpleNamespace(value="failed"),
        error="no incident could be analyzed; see incident analysis outcomes",
    )
    monkeypatch.setattr(evaluation, "build_production_pipeline", lambda *_: lambda __: failed_result)

    diagnosis = evaluation.run_roottrace(evaluation.load_scenarios()[0], {})

    assert diagnosis.layer is None and diagnosis.component is None
    assert diagnosis.failure is not None
    assert "provider/pipeline failure" in diagnosis.failure
    assert "specialist_failed" in diagnosis.failure


def test_gemini_provider_http_failure_is_reported(monkeypatch: Any) -> None:
    def unavailable(*_: object, **__: object) -> None:
        raise HTTPError("https://example.test", 503, "unavailable", {}, None)

    monkeypatch.setattr(evaluation, "urlopen", unavailable)

    result = evaluation.run_gemini_baseline(evaluation.load_scenarios()[0], "test-key", "gemini-test", 1)

    assert result.failure == "Gemini API returned HTTP 503"
    assert result.layer is None and result.component is None


def test_gemini_retries_rate_limits_after_retry_after(monkeypatch: Any) -> None:
    scenario = evaluation.load_scenarios()[0]
    answer = {"layer": scenario.expected_layer, "component_id": scenario.expected_component}
    response_data = {"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]}

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(response_data).encode()

    attempts: list[int] = []
    delays: list[float] = []

    def fake_urlopen(*_: object, **__: object) -> Response:
        attempts.append(1)
        if len(attempts) == 1:
            raise HTTPError("https://example.test", 429, "rate limited", {"Retry-After": "4"}, None)
        return Response()

    monkeypatch.setattr(evaluation, "urlopen", fake_urlopen)
    monkeypatch.setattr(evaluation.time, "sleep", delays.append)

    result = evaluation.run_gemini_baseline(scenario, "test-key", "gemini-test", 10)

    assert len(attempts) == 2
    assert delays == [4.0]
    assert result.failure is None
    assert (result.layer, result.component) == (scenario.expected_layer, scenario.expected_component)


def test_gemini_stops_after_bounded_rate_limit_retries(monkeypatch: Any) -> None:
    attempts: list[int] = []
    delays: list[float] = []

    def always_rate_limited(*_: object, **__: object) -> None:
        attempts.append(1)
        raise HTTPError("https://example.test", 429, "rate limited", {}, None)

    monkeypatch.setattr(evaluation, "urlopen", always_rate_limited)
    monkeypatch.setattr(evaluation.time, "sleep", delays.append)

    result = evaluation.run_gemini_baseline(
        evaluation.load_scenarios()[0],
        "test-key",
        "gemini-test",
        10,
        rate_limit_retries=2,
        retry_backoff_seconds=3,
    )

    assert len(attempts) == 3
    assert delays == [3, 6]
    assert result.failure == "Gemini API returned HTTP 429"


def test_gemini_does_not_wait_hours_for_a_daily_quota(monkeypatch: Any) -> None:
    delays: list[float] = []

    def daily_quota_used(*_: object, **__: object) -> None:
        raise HTTPError("https://example.test", 429, "rate limited", {"Retry-After": "80656"}, None)

    monkeypatch.setattr(evaluation, "urlopen", daily_quota_used)
    monkeypatch.setattr(evaluation.time, "sleep", delays.append)

    result = evaluation.run_gemini_baseline(evaluation.load_scenarios()[0], "test-key", "gemini-test", 10)

    assert delays == []
    assert result.failure == "Gemini API returned HTTP 429"


def test_gemini_scenario_requests_are_spaced(monkeypatch: Any) -> None:
    scenarios = evaluation.load_scenarios()
    delays: list[float] = []
    monkeypatch.setattr(evaluation.time, "sleep", delays.append)
    monkeypatch.setattr(
        evaluation,
        "run_gemini_baseline",
        lambda scenario, *_, **__: evaluation.Diagnosis(layer=scenario.expected_layer),
    )

    results = evaluation.run_gemini_baselines(scenarios, "test-key", "gemini-test", 10, 6)

    assert len(results) == len(scenarios)
    assert delays == [6] * (len(scenarios) - 1)
    delays.clear()
    evaluation.run_gemini_baselines(scenarios, None, "gemini-test", 10, 6)
    assert delays == []


def test_rendered_table_includes_every_scenario_and_misses() -> None:
    scenarios = evaluation.load_scenarios()
    roottrace = [
        evaluation.Diagnosis(layer=scenario.expected_layer, component=scenario.expected_component)
        for scenario in scenarios
    ]
    baseline = [
        evaluation.Diagnosis(layer="database", component="wrong-component")
        for _ in scenarios
    ]

    table = evaluation.render_table(scenarios, roottrace, baseline)

    for scenario in scenarios:
        assert f"| {scenario.name} |" in table
    assert "✓/✓" in table
    assert "✗/✗" in table
    assert "N/A" in table


def test_roottrace_extracts_top_one_report(monkeypatch: Any) -> None:
    scenario = evaluation.load_scenarios()[0]
    report = {
        "root_cause_layer": scenario.expected_layer,
        "root_cause_component": {"component_id": scenario.expected_component},
    }
    fake_result = type("Result", (), {"artifacts": [(evaluation.ArtifactKind.REPORT, report)]})()
    monkeypatch.setattr(evaluation, "build_production_pipeline", lambda *_: lambda __: fake_result)

    diagnosis = evaluation.run_roottrace(scenario, {})

    assert diagnosis.layer == scenario.expected_layer
    assert diagnosis.component == scenario.expected_component
    assert diagnosis.failure is None


def test_main_runs_both_providers_for_every_scenario_when_configured(monkeypatch: Any, capsys: Any) -> None:
    scenarios = evaluation.load_scenarios()
    roottrace_calls: list[str] = []
    gemini_calls: list[str] = []
    monkeypatch.setattr(evaluation, "roottrace_configuration_error", lambda _: None)

    def roottrace(scenario: evaluation.Scenario, _: dict[str, str]) -> evaluation.Diagnosis:
        roottrace_calls.append(scenario.name)
        return evaluation.Diagnosis(layer=scenario.expected_layer, component=scenario.expected_component)

    def gemini(
        received: list[evaluation.Scenario],
        api_key: str | None,
        model: str,
        timeout: float,
        interval: float,
        *,
        api_key_env: str,
    ) -> list[evaluation.Diagnosis]:
        assert api_key == "test-key"
        assert model == "gemini-free-test"
        assert api_key_env == "GEMINI_TEST_KEY"
        gemini_calls.extend(scenario.name for scenario in received)
        return [
            evaluation.Diagnosis(layer=scenario.expected_layer, component=scenario.expected_component)
            for scenario in received
        ]

    monkeypatch.setattr(evaluation, "run_roottrace", roottrace)
    monkeypatch.setattr(evaluation, "run_gemini_baselines", gemini)

    result = evaluation.main(
        [],
        {
            "GEMINI_TEST_KEY": "test-key",
            "GEMINI_API_KEY_ENV": "GEMINI_TEST_KEY",
            "GEMINI_MODEL": "gemini-free-test",
        },
    )

    assert result == 0
    assert roottrace_calls == [scenario.name for scenario in scenarios]
    assert gemini_calls == [scenario.name for scenario in scenarios]
    output = capsys.readouterr().out
    assert all(f"| {scenario.name} |" in output for scenario in scenarios)


def test_main_returns_failure_for_missing_configuration_without_model_calls(monkeypatch: Any, capsys: Any) -> None:
    def unexpected_request(*_: object, **__: object) -> None:
        raise AssertionError("provider request should not be made without credentials")

    monkeypatch.setattr(evaluation, "urlopen", unexpected_request)

    result = evaluation.main([], {})

    assert result == 1
    output = capsys.readouterr().out
    assert "CLOUDRCA_PROFILE" in output
    assert "GEMINI_API_KEY is not configured" in output
    assert len([line for line in output.splitlines() if line.startswith("| ")]) == 17


def test_main_returns_failure_when_a_provider_fails_for_a_scenario(monkeypatch: Any, capsys: Any) -> None:
    monkeypatch.setattr(evaluation, "roottrace_configuration_error", lambda _: None)
    monkeypatch.setattr(
        evaluation,
        "run_roottrace",
        lambda scenario, _: evaluation.Diagnosis(layer=scenario.expected_layer, component=scenario.expected_component),
    )
    monkeypatch.setattr(
        evaluation,
        "run_gemini_baselines",
        lambda received, *_args, **_kwargs: [
            evaluation.Diagnosis(failure="Gemini API returned HTTP 503")
            if index == 0
            else evaluation.Diagnosis(layer=scenario.expected_layer, component=scenario.expected_component)
            for index, scenario in enumerate(received)
        ],
    )

    result = evaluation.main([], {"GEMINI_API_KEY": "test-key"})

    assert result == 1
    assert "Gemini API returned HTTP 503" in capsys.readouterr().out
