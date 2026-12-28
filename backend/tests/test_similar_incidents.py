"""Similar past incidents and reference notes: hints only, never evidence."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend.api import ArtifactKind, JobRepository, JobStatus, create_app
from cloudrca_backend.contracts import Layer
from cloudrca_backend.knowledge import KnowledgeChunk, RetrievedChunk
from cloudrca_backend.pipeline import RcaPipeline, production_knowledge_search
from cloudrca_backend.routing import load_routing_config
from cloudrca_backend.settings import SettingsError
from fastapi.testclient import TestClient

POOL = ["order failed: connection pool exhausted after 1.000s", "HTTP 503 response for POST /orders"]


class History:
    def __init__(self, tmp_path: Path) -> None:
        self.repository = JobRepository(tmp_path / "history.sqlite3")
        self.client = TestClient(create_app(tmp_path / "history.sqlite3"))

    def add(
        self,
        day: int,
        messages: list[str],
        *,
        name: str | None = None,
        component: str = "orders",
        outcome: str = "rca_reported",
    ) -> str:
        job = self.repository.create({}, owner_id="987654321").job_id
        ids = [f"event-{day}-{index}" for index in range(len(messages))]
        for event_id, message in zip(ids, messages, strict=True):
            self.repository.save_artifact(
                job, ArtifactKind.EVENT, {"event_id": event_id, "severity": "error", "message": message}
            )
        self.repository.save_artifact(
            job, ArtifactKind.EVENT, {"event_id": "other", "severity": "error", "message": "not part of this incident"}
        )
        return self.repository.save_artifact(
            job,
            ArtifactKind.INCIDENT,
            {
                "incident_id": name or f"incident-{day}",
                "timestamp": f"2026-12-{day:02}T10:00:00+00:00",
                "analysis_outcome": outcome,
                "affected_layers": ["application"],
                "affected_components": [{"component_id": component}],
                "event_ids": ids,
                "summary": f"day {day}",
            },
        ).artifact_id

    def similar(self, incident: str) -> list[dict[str, Any]]:
        response = self.client.get(f"/api/v1/incidents/{incident}/similar")
        assert response.status_code == 200
        return response.json()


@pytest.fixture
def history(tmp_path: Path) -> History:
    return History(tmp_path)


def test_a_repeated_fault_links_to_the_earlier_incident_with_the_reason(history: History) -> None:
    first = history.add(1, POOL)
    second = history.add(2, [POOL[0].replace("1.000", "1.034"), POOL[1]])
    [match] = history.similar(second)
    assert match["artifact_id"] == first and match["summary"] == "day 1" and match["score"] == 1.0
    assert match["components"] == ["orders"] and len(match["signals"]) == 2
    assert history.similar(first) == []  # later incidents are not "earlier"


def test_unrelated_faults_do_not_match(history: History) -> None:
    history.add(1, ["disk is full", "write failed", POOL[1]])  # shares only the 503 symptom
    history.add(2, POOL, component="billing")
    history.add(3, POOL, outcome="rca_failed")
    assert history.similar(history.add(4, POOL)) == []


def test_repeated_analyses_of_the_same_logs_count_once(history: History) -> None:
    for _ in range(3):
        history.add(1, POOL, name="same-logs")
    assert len(history.similar(history.add(2, POOL))) == 1
    assert history.similar(history.add(1, POOL, name="same-logs")) == []


def test_unknown_incident_is_not_found(history: History) -> None:
    assert history.client.get("/api/v1/incidents/missing/similar").status_code == 404


def _run(
    aiops_jsonl: bytes, scripted_jcode: Any, agents_for: Any, search: Any
) -> tuple[JobStatus, list[dict[str, Any]]]:
    transport = scripted_jcode()
    routing = load_routing_config("config/routing/aiops2025.yaml")
    pipeline = RcaPipeline(
        lambda _: ("a.jsonl", aiops_jsonl), lambda: agents_for(transport), routing, knowledge_search=search
    )
    return pipeline({"dataset_id": "d"}).status, transport.prompts["main_rca"]


def test_reference_notes_reach_the_main_agent_and_a_failed_search_does_not_stop_it(
    aiops_jsonl: bytes, scripted_jcode: Any, agents_for: Any
) -> None:
    note = RetrievedChunk(
        KnowledgeChunk("note-1", "guide", "Timeouts", "1", Layer.DATABASE, "Redis", "Check the slow log."), 0.9
    )
    queries: list[str] = []

    def search(query: str) -> tuple[RetrievedChunk, ...]:
        queries.append(query)
        return (note,)

    status, prompts = _run(aiops_jsonl, scripted_jcode, agents_for, search)
    assert status is JobStatus.COMPLETED and queries and all(queries)
    assert any(item["chunk_id"] == "note-1" for prompt in prompts for item in prompt["knowledge"])

    def broken(_: str) -> tuple[RetrievedChunk, ...]:
        raise OSError("model download failed")

    status, prompts = _run(aiops_jsonl, scripted_jcode, agents_for, broken)
    assert status is JobStatus.COMPLETED and all(prompt["knowledge"] == [] for prompt in prompts)


def test_reference_notes_are_off_by_default_and_need_a_built_database(tmp_path: Path) -> None:
    assert production_knowledge_search({}) is None
    with pytest.raises(SettingsError):
        production_knowledge_search({"CLOUDRCA_KNOWLEDGE_DATABASE": str(tmp_path / "missing.sqlite3")})
