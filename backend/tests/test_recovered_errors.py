"""An error that had cleared before a failure began is shown as cleared and rejected as its cause."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend.anomaly_signals import recovered_errors
from cloudrca_backend.contracts import NormalizedEvent
from cloudrca_backend.main_rca_agent import MainRcaAgent, MainRcaRequest, build_main_rca_prompt
from cloudrca_backend.normalization import normalize_file
from test_main_rca_agent import Transport, config, report
from test_main_rca_agent import request as base_request

BASE = {"instance_id": "i-0abc", "scenario": "live", "source": "aws.cloudwatch.logs"}


def error(second: int, service: str = "orders", message: str = "order_rejected_insufficient_stock") -> dict[str, Any]:
    return {**BASE, "cloudrca_record": "app.error", "event_id": f"e-{service}-{second}", "timestamp": f"2026-12-28T18:00:{second:02d}Z",
            "service": service, "error_class": "ApplicationLogError", "level": "ERROR", "message": message, "route": "/orders",
            "reported_by": "application"}


def window(second: int, service: str = "orders", failed: int = 0, route: str = "/orders") -> dict[str, Any]:
    return {**BASE, "cloudrca_record": "app.request_summary", "event_id": f"w-{service}-{second}-{route}", "timestamp": f"2026-12-28T18:00:{second:02d}Z",
            "service": service, "window_seconds": 10, "request_count": 4, "error_5xx_count": failed, "write_count": 4,
            "p95_duration_ms": 5.0, "max_duration_ms": 5.0, "route": route}


def events(tmp_path: Path, *records: dict[str, Any]) -> tuple[NormalizedEvent, ...]:
    path = tmp_path / "live.jsonl"
    path.write_text("\n".join(json.dumps(record) for record in records))
    batch = normalize_file(path)
    assert len(batch.events) == len(records)
    return tuple(batch.events)


def test_an_error_followed_by_clean_requests_has_recovered(tmp_path: Path) -> None:
    logged = events(tmp_path, error(5), window(0), window(10), window(20))
    [(event_id, recovered)] = recovered_errors(logged).items()
    assert next(item for item in logged if item.event_id == event_id).message.endswith("order_rejected_insufficient_stock")
    assert recovered.recovered_at.second == 20 and recovered.clean_requests == 8


@pytest.mark.parametrize("later", [
    [],  # no traffic afterwards
    [window(0)],  # the window that contains the error
    [window(10, failed=1)],  # still failing
    [window(10), error(12, message="another_error")],  # refused with a 4xx, which the 5xx count does not show
    [window(10), error(30)],  # the same error came back
    [window(10, service="gateway")],  # another service
    [window(10, route="/readyz")],  # another route
])
def test_an_error_is_not_called_recovered_without_proof(tmp_path: Path, later: list[dict[str, Any]]) -> None:
    logged = events(tmp_path, error(5), *later)
    first = min((item for item in logged if item.metadata["record_kind"] == "app.error"), key=lambda item: item.timestamp)
    assert first.event_id not in recovered_errors(logged)


def outage(tmp_path: Path) -> tuple[MainRcaRequest, str, str]:
    logged = events(tmp_path, error(5), window(10), error(40, "gateway", "orders_service_unavailable: Connection refused"))
    old, new = sorted((item for item in logged if item.metadata["record_kind"] == "app.error"), key=lambda item: item.timestamp)
    base = base_request()
    [source] = base.incident.source_events
    sources = (source, *(source.model_copy(update={"evidence_id": f"evidence-{item.event_id}", "reference_id": item.event_id}) for item in logged))
    return base.model_copy(update={"events": logged, "incident": base.incident.model_copy(update={"source_events": sources})}), old.event_id, new.event_id


def blaming(cause: str, effect: str) -> str:
    answer = json.loads(report())
    answer["causal_chain"][0].update(cause_id=cause, effect_id=effect)
    return json.dumps(answer)


def test_blaming_a_recovered_error_is_sent_back_for_repair(tmp_path: Path) -> None:
    incident, old, new = outage(tmp_path)
    result = MainRcaAgent(config(), Transport([blaming(old, new), report()])).analyze(incident)
    assert result.metadata.repair_count == 1
    assert MainRcaAgent(config(), Transport([blaming(new, old)])).analyze(incident).metadata.repair_count == 0


def test_the_prompt_lists_recovered_errors_only_when_there_are_some(tmp_path: Path) -> None:
    incident, old, _ = outage(tmp_path)
    prompt = build_main_rca_prompt(incident, "v")
    assert "7. recovered_errors" in prompt
    [listed] = json.loads(prompt.split("\nINPUT=")[1])["recovered_errors"]
    assert listed == {"event_id": old, "recovered_at": "2026-12-28T18:00:20Z", "clean_requests": 4}
    assert "recovered_errors" not in build_main_rca_prompt(base_request(), "v")
