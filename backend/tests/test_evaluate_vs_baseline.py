from __future__ import annotations

import csv
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest
from cloudrca_backend.normalization import normalize_file

from scripts import evaluate_vs_baseline as evaluation


def test_scenario_files_have_fifteen_known_fault_labels_and_normalize() -> None:
    scenarios = evaluation.load_scenarios()
    assert len(scenarios) == 15
    assert len({item.scenario_id for item in scenarios}) == 15
    assert {
        "lab_inventory_crash", "lab_orders_crash", "lab_inventory_latency_timeout", "lab_orders_latency_timeout",
        "lab_orders_pool_exhaustion", "lab_inventory_pool_exhaustion",
    } <= {item.scenario_id for item in scenarios}
    for scenario in scenarios:
        expected = json.loads(scenario.dataset.with_suffix(".expected.json").read_text(encoding="utf-8"))
        assert expected["synthetic"] is True
        assert expected["source"]
        assert scenario.dataset.is_file()
        batch = normalize_file(scenario.dataset)
        assert batch.statistics.accepted > 0, scenario.scenario_id
        assert not batch.rejected, (scenario.scenario_id, batch.rejected)
        assert scenario.expected_layer in {"database", "vm_guest_os", "host_hypervisor", "application"}
        assert scenario.expected_component and scenario.expected_cause
        assert scenario.input_sha256 and scenario.expected_sha256


def test_scenario_loader_rejects_unlabelled_dataset(tmp_path: Path) -> None:
    (tmp_path / "one.jsonl").write_text('{"event_id":"e1"}\n', encoding="utf-8")
    with pytest.raises(ValueError, match="dataset/label count differs"):
        evaluation.load_scenarios(tmp_path, expected_count=None)


def test_scenario_loader_rejects_invalid_expected_layer(tmp_path: Path) -> None:
    (tmp_path / "one.jsonl").write_text('{"event_id":"e1"}\n', encoding="utf-8")
    (tmp_path / "one.expected.json").write_text(json.dumps({
        "scenario_id": "one", "description": "test", "source": "test", "synthetic": True, "dataset": "one.jsonl",
        "expected": {"layer": "unknown", "component_id": "x", "cause": "y"},
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported expected layer"):
        evaluation.load_scenarios(tmp_path, expected_count=None)


def test_score_counts_wrong_answers_and_failures_in_accuracy() -> None:
    scenarios = evaluation.load_scenarios()
    results = [evaluation.Diagnosis("success", item.expected_layer, item.expected_component) for item in scenarios]
    results[0] = evaluation.Diagnosis("success", "database", "wrong-component")
    results[1] = evaluation.Diagnosis("provider_failure", failure="no provider")
    results[2] = evaluation.Diagnosis("missing_response", failure="empty response")
    result = evaluation._score(scenarios, results)
    assert result["scenario_count"] == 15
    assert result["measured_count"] == 15
    assert result["exact_correct"] == 12
    assert result["layer_correct"] == 12
    assert result["status_counts"] == {
        "success": 13, "provider_failure": 1, "missing_response": 1, "not_run": 0, "blocked": 0,
    }


def test_gemini_preflight_requires_fresh_no_billing_account_evidence(tmp_path: Path) -> None:
    attestation = tmp_path / "free.json"
    attestation.write_text(json.dumps({
        "model": "gemini-3.8-flash", "tier": "free", "paid_billing_enabled": False,
        "key_project_verified": True, "free_model_available": True, "requests_remaining": 30,
        "checked_at": datetime.now(UTC).isoformat(),
    }), encoding="utf-8")
    checked = evaluation.validate_free_tier_attestation(attestation, "gemini-3.8-flash", 30)
    assert checked["paid_billing_enabled"] is False
    assert checked["requests_remaining"] == 30
    with pytest.raises(ValueError, match="at least 31"):
        evaluation.validate_free_tier_attestation(attestation, "gemini-3.8-flash", 31)


def test_gemini_preflight_rejects_enabled_billing(tmp_path: Path) -> None:
    attestation = tmp_path / "free.json"
    attestation.write_text(json.dumps({
        "model": "gemini-3.8-flash", "tier": "free", "paid_billing_enabled": True,
        "key_project_verified": True, "free_model_available": True, "requests_remaining": 30,
        "checked_at": datetime.now(UTC).isoformat(),
    }), encoding="utf-8")
    with pytest.raises(ValueError, match="paid billing is disabled"):
        evaluation.validate_free_tier_attestation(attestation, "gemini-3.8-flash", 30)


def test_gemini_without_credentials_records_not_run_without_request(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evaluation, "urlopen", lambda *_args, **_kwargs: pytest.fail("unconfigured baseline called Gemini"))
    result = evaluation.run_gemini_baseline(evaluation.load_scenarios()[0], None, "gemini-3.8-flash", 5)
    assert result.status == "not_run"
    assert result.failure == "GEMINI_API_KEY is not configured"


def test_missing_gemini_candidate_is_a_missing_response() -> None:
    with pytest.raises(evaluation.MissingResponseError, match="no candidate"):
        evaluation._parse_gemini_response({"candidates": []})


def test_baseline_prompt_refinement_is_versioned_and_causal() -> None:
    assert "most likely faulty component" in evaluation.BASELINE_PROMPTS["v1"]
    assert "distinguish the initiating fault from downstream errors" in evaluation.BASELINE_PROMPTS["v2"]


def test_default_preflight_never_calls_providers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evaluation, "run_roottrace", lambda *_args, **_kwargs: pytest.fail("preflight ran RootTrace"))
    monkeypatch.setattr(evaluation, "run_gemini_baseline", lambda *_args, **_kwargs: pytest.fail("preflight called Gemini"))
    status = evaluation.main(["--preflight", "--free-tier-attestation", str(tmp_path / "missing.json")])
    assert status == 2


def test_live_mode_exits_before_provider_calls_without_attestation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(evaluation, "run_roottrace", lambda *_args, **_kwargs: pytest.fail("live call started before preflight"))
    monkeypatch.setattr(evaluation, "run_gemini_baseline", lambda *_args, **_kwargs: pytest.fail("Gemini called before preflight"))
    with pytest.raises(SystemExit, match="2"):
        evaluation.main(["--live-gemini", "--free-tier-attestation", str(tmp_path / "missing.json")])


def test_remote_roottrace_provider_is_blocked_before_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = evaluation.load_scenarios()[0]
    monkeypatch.setattr(evaluation, "build_production_pipeline", lambda *_args: pytest.fail("remote provider was used"))
    result = evaluation.run_roottrace(scenario, {"CLOUDRCA_GLM_BASE_URL": "https://example.invalid/v1", "CLOUDRCA_GLM_MODEL": "remote-model"})
    assert result.status == "blocked"
    assert "Remote provider endpoint blocked" in (result.failure or "")


def test_gemini_baseline_sends_same_dataset_once_and_keeps_raw_response(monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = evaluation.load_scenarios()[0]
    response_data = {
        "modelVersion": "gemini-test-version",
        "candidates": [{"content": {"parts": [{
            "text": '{"layer":"database","component_id":"db","cause":"fixture"}',
        }]}}],
        "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5},
    }
    requests: list[Any] = []

    class Response:
        def __enter__(self) -> Response:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(response_data).encode()

    def fake_urlopen(request: Any, timeout: float) -> Response:
        requests.append(request)
        body = json.loads(request.data)
        assert scenario.dataset.read_text(encoding="utf-8") in body["contents"][0]["parts"][0]["text"]
        assert "maxOutputTokens" not in body["generationConfig"]  # a cap would cut off thinking models
        assert timeout == 7
        return Response()

    monkeypatch.setattr(evaluation, "urlopen", fake_urlopen)
    result = evaluation.run_gemini_baseline(scenario, "test-key", "gemini-test", 7)
    assert len(requests) == 1
    assert requests[0].method == "POST"
    assert requests[0].get_header("X-goog-api-key") == "test-key"
    assert "test-key" not in requests[0].full_url
    assert result.model == "gemini-test-version"
    assert result.input_tokens == 10 and result.output_tokens == 5
    assert result.raw_output == response_data


@pytest.mark.parametrize(("retry_after", "calls", "waits"), [({}, 3, [3, 6]), ({"Retry-After": "4"}, 3, [4, 4]), ({"Retry-After": "80656"}, 1, [])])
def test_gemini_rate_limits_are_retried_like_roottrace_but_never_for_hours(
    monkeypatch: pytest.MonkeyPatch, retry_after: dict[str, str], calls: int, waits: list[float],
) -> None:
    attempts: list[int] = []
    delays: list[float] = []

    def rate_limited(*_args: object, **_kwargs: object) -> None:
        attempts.append(1)
        raise HTTPError("https://example.test", 429, "rate limited", retry_after, None)  # type: ignore[arg-type]

    monkeypatch.setattr(evaluation, "urlopen", rate_limited)
    monkeypatch.setattr(evaluation.time, "sleep", delays.append)
    result = evaluation.run_gemini_baseline(evaluation.load_scenarios()[0], "test-key", "gemini-test", 1, retry_backoff_seconds=3)
    assert len(attempts) == calls and delays == waits
    assert result.status == "provider_failure" and result.failure == "Gemini API returned HTTP 429"


LIVE = {
    "CLOUDRCA_GLM_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai/", "CLOUDRCA_GLM_MODEL": "gemini-test",
    "CLOUDRCA_QWEN_BASE_URL": "https://openrouter.ai/api/v1", "CLOUDRCA_QWEN_MODEL": "some/model:free",
}


def test_live_run_uses_the_real_setup_with_normal_retries_and_corrections(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []

    def pipeline(_loader: object, values: dict[str, str]) -> Any:
        seen.append(values)
        raise RuntimeError("stop before any call")

    monkeypatch.setattr(evaluation, "build_production_pipeline", pipeline)
    scenario = evaluation.load_scenarios()[0]
    evaluation.run_roottrace(scenario, {**LIVE, "CLOUDRCA_MAIN_RCA_MAX_REPAIR_ATTEMPTS": "3"}, live_model="gemini-test")
    assert seen[0]["CLOUDRCA_MAIN_RCA_MAX_REPAIR_ATTEMPTS"] == "3" and seen[0]["CLOUDRCA_MAIN_RCA_FALLBACK"] == "off"
    assert "CLOUDRCA_SPECIALIST_MAX_RETRIES" not in seen[0]  # the app's own default applies


@pytest.mark.parametrize("change", [
    {"CLOUDRCA_QWEN_MODEL": "some/paid-model"}, {"CLOUDRCA_QWEN_BASE_URL": "https://example.invalid/v1"},
    {"CLOUDRCA_GLM_MODEL": "another-model"}, {"CLOUDRCA_GLM_BASE_URL": "https://example.invalid/v1"},
])
def test_live_run_blocks_paid_or_different_models(monkeypatch: pytest.MonkeyPatch, change: dict[str, str]) -> None:
    monkeypatch.setattr(evaluation, "build_production_pipeline", lambda *_args: pytest.fail("a blocked provider was used"))
    assert evaluation.run_roottrace(evaluation.load_scenarios()[0], {**LIVE, **change}, live_model="gemini-test").status == "blocked"


def test_requests_needed_counts_corrections() -> None:
    scenarios = evaluation.load_scenarios()
    incidents = sum(map(evaluation.count_incidents, scenarios))
    assert incidents >= len(scenarios)
    assert evaluation.requests_needed(scenarios, {}) == incidents * 4 + 15
    assert evaluation.requests_needed(scenarios, {"CLOUDRCA_MAIN_RCA_MAX_REPAIR_ATTEMPTS": "1"}) == incidents * 2 + 15


def test_lab_and_aiops_logs_do_not_name_the_fault() -> None:
    for scenario in evaluation.load_scenarios():
        if scenario.scenario_id.startswith(("lab_", "aiops_")):
            text = scenario.dataset.read_text(encoding="utf-8").lower()
            for word in ("crash", "injected", "delay", "stress", "issue20", "fixture-case", "exhaustion", "failure\""):
                assert word not in text, (scenario.scenario_id, word)


def test_roottrace_extracts_top_one_report_from_local_pipeline(monkeypatch: pytest.MonkeyPatch) -> None:
    scenario = evaluation.load_scenarios()[0]
    report = {
        "root_cause_layer": scenario.expected_layer,
        "root_cause_component": {"component_id": scenario.expected_component},
        "probable_root_cause": "synthetic test response",
        "runtime": {"model": "local-model"},
    }
    fake_result = type("Result", (), {"artifacts": [(evaluation.ArtifactKind.REPORT, report)]})()
    monkeypatch.setattr(evaluation, "build_production_pipeline", lambda *_args: lambda __: fake_result)
    diagnosis = evaluation.run_roottrace(scenario, {})
    assert diagnosis.layer == scenario.expected_layer
    assert diagnosis.component == scenario.expected_component
    assert diagnosis.model == "local-model"
    assert diagnosis.failure is None


def test_the_most_confident_report_is_the_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    def report(component: str, score: float) -> dict[str, Any]:
        return {"root_cause_layer": "application", "root_cause_component": {"component_id": component}, "confidence": {"score": score}}

    usage = {"main_rca_usage": {"input_tokens": 10, "output_tokens": 2}}
    kinds = evaluation.ArtifactKind
    artifacts = [(kinds.REPORT, report("healthy", 0.2)), (kinds.REPORT, report("broken", 0.9)), (kinds.INCIDENT, usage), (kinds.INCIDENT, usage)]
    monkeypatch.setattr(evaluation, "build_production_pipeline", lambda *_args: lambda __: type("Result", (), {"artifacts": artifacts})())
    diagnosis = evaluation.run_roottrace(evaluation.load_scenarios()[0], {})
    assert diagnosis.component == "broken" and (diagnosis.input_tokens, diagnosis.output_tokens) == (20, 4)


def test_json_and_csv_exports_keep_all_provider_scenario_pairs(tmp_path: Path) -> None:
    scenarios = evaluation.load_scenarios()
    payload: dict[str, Any] = {
        "roottrace_results": [evaluation._diagnosis_dict(evaluation.Diagnosis("provider_failure", failure="not configured")) for _ in scenarios],
        "gemini_results": [evaluation._diagnosis_dict(evaluation.Diagnosis("not_run", failure="API quota not approved")) for _ in scenarios],
    }
    json_path, csv_path = evaluation._write_exports(tmp_path, "test", payload, scenarios)
    assert len(json.loads(json_path.read_text(encoding="utf-8"))["roottrace_results"]) == 15
    with csv_path.open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 30
    assert sum(row["status"] == "not_run" for row in rows) == 15
