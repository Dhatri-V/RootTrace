"""Issue #16 main RCA agent tests using the existing fake JCode boundary."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

import pytest
from cloudrca_backend.contracts import ComponentRef, EvidenceReference, Layer, TimeWindow
from cloudrca_backend.correlation import CorrelationGraph
from cloudrca_backend.incident_grouping import CandidateIncident, GroupingRationale, GroupingReasonType
from cloudrca_backend.main_rca_agent import (
    MainRcaAgent,
    MainRcaError,
    MainRcaRequest,
    fallback_config,
    load_main_rca_runtime_config,
)
from cloudrca_backend.pipeline import production_agents
from cloudrca_backend.settings import Profile, Settings, SettingsError
from cloudrca_backend.specialist_runtime import (
    JCodeConfigurationError,
    JCodeProviderError,
    JCodeResponse,
    JCodeSession,
    JCodeTimeoutError,
    SpecialistFailureCode,
    SpecialistRuntimeConfig,
    TokenUsage,
)


def config() -> SpecialistRuntimeConfig:
    return SpecialistRuntimeConfig(jcode_binary="jcode", provider_profile="zai", provider_base_url="http://localhost:11434/v1", model="glm-5.3", timeout_seconds=10, max_events=10, max_prompt_characters=100_000, max_repair_attempts=1, prompt_version="main-v1")


def request() -> MainRcaRequest:
    event = EvidenceReference(evidence_id="evidence-1", kind="event", reference_id="event-1")
    component = ComponentRef(component_id="host-1", kind="host", layer="host_hypervisor")
    incident = CandidateIncident(incident_id="incident-1", time_window=TimeWindow(start=datetime(2025, 1, 1, tzinfo=timezone.utc), end=datetime(2025, 1, 1, tzinfo=timezone.utc)), source_events=(event,), affected_components=(component,), affected_layers={Layer.HYPERVISOR}, rationales=(GroupingRationale(reason=GroupingReasonType.SINGLETON, event_ids=("event-1",)),))
    return MainRcaRequest(incident=incident, graph=CorrelationGraph(incident_id="incident-1", nodes=()))


def report(reference: str = "event-1", uncertainty: str | None = None) -> str:
    return json.dumps({"incident_id": "incident-1", "probable_root_cause": "Host storage contention", "root_cause_layer": "host_hypervisor", "root_cause_component": {"component_id": "host-1", "kind": "host", "layer": "host_hypervisor"}, "timeline": [{"timestamp": "2025-01-01T00:00:00Z", "summary": "Host queue rose", "event_ids": ["event-1"]}], "causal_chain": [{"cause_id": "host-1", "effect_id": "event-1", "summary": "Host delay affected the event", "confidence": {"score": 0.8, "level": "high"}, "evidence": [{"evidence_id": "cite-1", "kind": "event", "reference_id": reference}]}], "evidence": [{"evidence_id": "cite-1", "kind": "event", "reference_id": reference}], "confidence": {"score": 0.8, "level": "high"}, "uncertainty": uncertainty, "runtime": {"provider": "bad", "model": "bad", "harness": "bad"}})


class Session:
    def __init__(self, actions: list[str | Exception]) -> None: self.actions = actions
    def complete(self, prompt: str, timeout_seconds: float) -> JCodeResponse:
        action = self.actions.pop(0)
        if isinstance(action, Exception):
            raise action
        return JCodeResponse(text=action, session_id="session-1", model="glm-5.3", usage=TokenUsage(input_tokens=2, output_tokens=3))


class Transport:
    def __init__(self, actions: list[str | Exception]) -> None: self.actions = actions
    @contextmanager
    def session(self, runtime_config: SpecialistRuntimeConfig, correlation_id: str) -> Iterator[JCodeSession]:
        del runtime_config, correlation_id
        yield Session(self.actions)


def test_golden_report_is_valid_and_runtime_is_configured() -> None:
    result = MainRcaAgent(config(), Transport([report()])).analyze(request())
    assert result.report.runtime.model == "glm-5.3"
    assert result.metadata.usage == TokenUsage(input_tokens=2, output_tokens=3)


def test_invalid_citation_repairs_then_fails_closed() -> None:
    result = MainRcaAgent(config(), Transport([report("unknown"), report()])).analyze(request())
    assert result.metadata.repair_count == 1
    with pytest.raises(MainRcaError, match="outside"):
        MainRcaAgent(config(), Transport([report("unknown"), report("unknown")])).analyze(request())


def test_timeout_is_typed() -> None:
    with pytest.raises(MainRcaError) as error:
        MainRcaAgent(config(), Transport([JCodeTimeoutError("late")])).analyze(request())
    assert error.value.code is SpecialistFailureCode.TIMEOUT


def test_invalid_provider_credential_is_a_clear_configuration_failure() -> None:
    with pytest.raises(MainRcaError, match="Provider authentication failed; check GEMINI_API_KEY") as error:
        MainRcaAgent(
            config(),
            Transport([JCodeConfigurationError("Provider authentication failed; check GEMINI_API_KEY")]),
        ).analyze(request())
    assert error.value.code is SpecialistFailureCode.CONFIGURATION


def test_gemini_runtime_requires_the_named_key_and_uses_configured_model() -> None:
    settings = Settings(Profile.TEST, Path("data"), Path("knowledge"), "jcode")
    values = {
        "CLOUDRCA_GLM_PROVIDER_PROFILE": "cloudrca-gemini",
        "CLOUDRCA_GLM_BASE_URL": "https://generativelanguage.googleapis.com/v1beta/openai/",
        "CLOUDRCA_GLM_MODEL": "gemini-3.8-flash",
        "CLOUDRCA_GLM_API_KEY_ENV": "GEMINI_API_KEY",
    }
    with pytest.raises(SettingsError, match="GEMINI_API_KEY"):
        load_main_rca_runtime_config(settings, values)

    runtime = load_main_rca_runtime_config(settings, {**values, "GEMINI_API_KEY": "test-key"})
    assert runtime.provider_base_url == values["CLOUDRCA_GLM_BASE_URL"]
    assert runtime.model == "gemini-3.8-flash"
    assert runtime.api_key_env == "GEMINI_API_KEY"
    assert "test-key" not in runtime.model_dump_json()


def test_transient_provider_error_retries_with_bounded_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    import cloudrca_backend.specialist_runtime as runtime_module

    delays: list[float] = []
    monkeypatch.setattr(runtime_module.time, "sleep", delays.append)
    runtime_config = config().model_copy(update={"max_retries": 2, "retry_backoff_seconds": 0.5})
    result = MainRcaAgent(runtime_config, Transport([JCodeProviderError("HTTP 429 rate limited"), report()])).analyze(request())
    assert result.report.runtime.model == "glm-5.3"
    assert delays == [0.5]


def test_repeated_temporary_provider_errors_end_in_typed_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    import cloudrca_backend.specialist_runtime as runtime_module

    delays: list[float] = []
    monkeypatch.setattr(runtime_module.time, "sleep", delays.append)
    runtime_config = config().model_copy(update={"max_retries": 2, "retry_backoff_seconds": 1})
    transport = Transport([JCodeProviderError("HTTP 503 unavailable")] * 3)
    with pytest.raises(MainRcaError) as error:
        MainRcaAgent(runtime_config, transport).analyze(request())
    assert error.value.code is SpecialistFailureCode.PROVIDER
    assert delays == [1, 2]


class ModelTransport:
    """Each model has its own scripted actions, so a test can see which one was asked."""

    def __init__(self, actions: dict[str, list[str | Exception]]) -> None:
        self.actions = actions
        self.asked: list[str] = []

    @contextmanager
    def session(self, runtime_config: SpecialistRuntimeConfig, correlation_id: str) -> Iterator[JCodeSession]:
        del correlation_id
        self.asked.append(runtime_config.model)
        yield Session(self.actions[runtime_config.model])


def backup() -> SpecialistRuntimeConfig | None:
    return fallback_config(config(), config().model_copy(update={"model": "backup-model", "provider_profile": "cloudrca-backup"}))


@pytest.mark.parametrize("failure", [JCodeProviderError("429 Too Many Requests: quota"), JCodeTimeoutError("late")])
def test_backup_model_answers_when_the_main_model_is_unavailable(failure: Exception) -> None:
    main = config().model_copy(update={"max_retries": 2})
    transport = ModelTransport({"glm-5.3": [failure], "backup-model": [report()]})
    result = MainRcaAgent(main, transport, fallback=backup()).analyze(request())
    assert transport.asked == ["glm-5.3", "backup-model"]
    assert result.report.runtime.model == result.metadata.model == "backup-model"


def test_backup_model_is_not_used_for_bad_credentials_or_invalid_reports() -> None:
    for actions in ([JCodeConfigurationError("check GEMINI_API_KEY")], [report("unknown"), report("unknown")]):
        transport = ModelTransport({"glm-5.3": actions, "backup-model": [report()]})
        with pytest.raises(MainRcaError):
            MainRcaAgent(config(), transport, fallback=backup()).analyze(request())
        assert transport.asked == ["glm-5.3"]


def test_backup_answer_is_checked_like_any_other_and_needs_a_different_model() -> None:
    transport = ModelTransport({"glm-5.3": [JCodeProviderError("503")], "backup-model": [report("unknown"), report("unknown")]})
    with pytest.raises(MainRcaError, match="outside"):
        MainRcaAgent(config(), transport, fallback=backup()).analyze(request())
    assert fallback_config(config(), config()) is None


@pytest.mark.parametrize(("setting", "expected"), [("on", "backup-model"), ("off", None)])
def test_production_agents_take_the_backup_from_the_specialist_settings(setting: str, expected: str | None) -> None:
    agent = production_agents({
        "CLOUDRCA_PROFILE": "test", "CLOUDRCA_DATA_DIR": "data", "CLOUDRCA_KNOWLEDGE_DIR": "knowledge", "CLOUDRCA_JCODE_BINARY": "jcode",
        "CLOUDRCA_QWEN_PROVIDER_PROFILE": "cloudrca-backup", "CLOUDRCA_QWEN_BASE_URL": "http://localhost:1/v1", "CLOUDRCA_QWEN_MODEL": "backup-model",
        "CLOUDRCA_GLM_PROVIDER_PROFILE": "cloudrca-main", "CLOUDRCA_GLM_BASE_URL": "http://localhost:2/v1", "CLOUDRCA_GLM_MODEL": "main-model",
        "CLOUDRCA_MAIN_RCA_FALLBACK": setting,
    }).main_rca
    assert isinstance(agent, MainRcaAgent)
    assert (agent._fallback.model if agent._fallback else None) == expected
