"""Incident history: one row per incident, correct totals, and nothing guessed."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend.api import ArtifactKind, JobRepository, create_app, incident_history_table
from cloudrca_backend.incident_history import build_row, error_name, summarize
from fastapi.testclient import TestClient
from sqlalchemy import insert

POOL = "common.database.DatabasePoolExhausted: order_persistence_failed: common.database.DatabasePoolExhausted: database pool exhausted after {} s"


def save(
    repository: JobRepository, key: str, minute: int, *, message: str = POOL.format(3), service: str = "orders",
    explained: bool = True, evidence: dict[str, Any] | None = None, outcome: str = "",
) -> str:
    job, start = repository.create({}).job_id, f"2026-12-28T18:{minute:02d}:00Z"
    events = [
        {"event_id": f"{key}-1", "timestamp": start, "service": service, "severity": "error", "message": message},
        *({"event_id": f"{key}-{n}", "timestamp": start, "service": "gateway", "severity": "error", "message": "HTTPStatusError: HTTP 503"} for n in (2, 3)),
        {"event_id": "another-incident", "timestamp": start, "service": service, "severity": "critical", "message": "not this one"},
    ]
    for event in events:
        repository.save_artifact(job, ArtifactKind.EVENT, event)
    if explained:
        repository.save_artifact(job, ArtifactKind.REPORT, {
            "incident_id": key, "probable_root_cause": f"Cause of {key}", "root_cause_layer": "application",
            "root_cause_component": {"component_id": service},
        })
    return repository.save_artifact(job, ArtifactKind.INCIDENT, {
        "incident_id": key, "time_window": {"start": start}, "event_ids": [f"{key}-{n}" for n in (1, 2, 3)],
        "analysis_outcome": outcome or ("rca_reported" if explained else "rca_failed"),
        **({"deployment_evidence": evidence} if evidence else {}),
    }).artifact_id


def roll_back(repository: JobRepository, key: str, state: str, commit: str, deployed_at: str) -> None:
    assert repository.claim_rollback(key, "Asha")
    repository.finish_rollback(key, state, {"change": {"commit": commit, "deployed_at": deployed_at}, "finished_at": "2026-12-28T18:30:00+00:00"})


@pytest.fixture
def repository(tmp_path: Path) -> JobRepository:
    repository = JobRepository(tmp_path / "jobs.sqlite3")
    repository.migrate()
    return repository


def history(repository: JobRepository, tmp_path: Path) -> Any:
    response = TestClient(create_app(tmp_path / "jobs.sqlite3")).get("/api/v1/history")
    assert response.status_code == 200
    return response.json()


def test_totals_for_sample_incidents(repository: JobRepository, tmp_path: Path) -> None:
    save(repository, "one", 10)
    save(repository, "two", 20, message=POOL.format(7))  # only the number differs, so it is the same error
    save(repository, "three", 30, message="disk full", service="inventory")
    save(repository, "four", 40, explained=False)
    save(repository, "quiet", 50, explained=False, outcome="no_anomaly_detected")
    roll_back(repository, "one", "recovered", "a" * 40, "2026-12-28T18:09:00Z")
    roll_back(repository, "two", "not_recovered", "b" * 40, "2026-12-28T18:19:00Z")

    found = history(repository, tmp_path)
    assert (found["incidents"], found["explained"]) == (4, 3), "a healthy period is not an incident"
    pool = "DatabasePoolExhausted: database pool exhausted after # s"
    assert [(c["service"], c["error"], c["incidents"]) for c in found["causes"]] == [("orders", pool, 2), ("inventory", "disk full", 1)]
    [fix] = found["fixes"]
    assert (fix["fix"], fix["error"], fix["tried"], fix["recovered"], fix["timed"]) == ("Rollback", pool, 2, 1, 1)
    assert [(r["commit_id"], r["recovered"]) for r in found["recent"]] == [(None, None), (None, None), ("b" * 40, False), ("a" * 40, True)]


def test_average_recovery_uses_only_timed_recoveries(repository: JobRepository) -> None:
    key = {"service": "orders", "error": "x", "fix": "Rollback", "artifact_id": "a", "source": "s", "occurred_at": "2026"}
    rows = [(True, 60.0), (True, 120.0), (True, None), (False, None)]
    with repository.engine.begin() as connection:
        for number, (recovered, seconds) in enumerate(rows):
            connection.execute(insert(incident_history_table).values(incident_key=str(number), recovered=recovered, recovery_seconds=seconds, **key))
        [fix] = summarize(connection, incident_history_table).fixes
    assert (fix.tried, fix.recovered, fix.timed, fix.recovery_seconds) == (4, 3, 2, 90.0)


def test_recovery_is_timed_from_the_first_error_after_the_bad_deployment() -> None:
    events = [{"timestamp": f"2026-12-28T18:{minute}:00Z", "severity": "error", "message": "x"} for minute in ("05", "11", "12")]
    detail = {"change": {"commit": "a", "deployed_at": "2026-12-28T18:10:00Z"}}
    rollback = {"state": "recovered", "detail": detail, "finished_at": "2026-12-28T18:14:30+00:00"}
    assert build_row({}, None, events, rollback)["recovery_seconds"] == 210
    assert build_row({}, None, events, {**rollback, "state": "not_recovered"})["recovery_seconds"] is None
    assert build_row({}, None, events, {**rollback, "finished_at": None})["recovery_seconds"] is None


def test_missing_values_stay_unknown(repository: JobRepository, tmp_path: Path) -> None:
    save(repository, "one", 10, evidence={"matches": [{"service": "gateway", "deployment": {"commit": "c" * 40}}]})
    [row] = history(repository, tmp_path)["recent"]
    assert row["commit_id"] is None, "another service's commit is not this incident's commit"
    assert (row["fix"], row["recovered"], row["recovery_seconds"]) == (None, None, None)


def test_a_suspected_commit_of_the_failing_service_is_recorded(repository: JobRepository, tmp_path: Path) -> None:
    save(repository, "one", 10, evidence={"matches": [{"service": "orders", "deployment": {"commit": "c" * 40}}]})
    assert history(repository, tmp_path)["recent"][0]["commit_id"] == "c" * 40


def test_repeated_analysis_counts_once_and_a_later_rollback_updates_the_row(repository: JobRepository, tmp_path: Path) -> None:
    explained = save(repository, "one", 10)
    save(repository, "one", 10, explained=False)
    first = history(repository, tmp_path)
    assert first["incidents"] == 1 and first["recent"][0]["artifact_id"] == explained and first["fixes"] == []

    assert repository.claim_rollback("one", "Asha")
    assert history(repository, tmp_path)["fixes"] == [], "a rollback that is still running has no result"
    repository.finish_rollback("one", "recovered", {"change": {"commit": "a" * 40, "deployed_at": "2026-12-28T18:09:00Z"}})
    after = history(repository, tmp_path)
    assert after["incidents"] == 1 and after["fixes"][0]["recovered"] == 1


def test_late_reports_fractions_and_missing_ids_are_handled(repository: JobRepository, tmp_path: Path) -> None:
    job = repository.create({}).job_id
    incident = {"incident_id": "one", "time_window": {"start": "2026-12-28T18:10:00Z"}, "analysis_outcome": "rca_reported"}
    repository.save_artifact(job, ArtifactKind.INCIDENT, incident)
    assert history(repository, tmp_path)["explained"] == 0
    repository.save_artifact(job, ArtifactKind.REPORT, {"incident_id": "one", "probable_root_cause": "Found later"})
    for _ in range(2):  # two incidents without an ID are still two
        repository.save_artifact(job, ArtifactKind.INCIDENT, {"timestamp": "2026-12-28T18:10:00.500000Z"})
    found = history(repository, tmp_path)
    assert (found["incidents"], found["explained"]) == (3, 1)
    assert [row["cause"] for row in found["recent"]] == [None, None, "Found later"], "newest first, also within one second"


@pytest.mark.parametrize(("message", "name"), [
    ("sqlite3.OperationalError: order_persistence_failed: sqlite3.OperationalError: table orders has no column named currency",
     "OperationalError: table orders has no column named currency"),
    ("HTTPStatusError: Observed HTTP 503 response for POST /orders", "HTTPStatusError: Observed HTTP # response for POST /orders"),
    ("Redis refused new connection: max number of clients reached", "max number of clients reached"),
    ("DatabasePoolExhausted", "DatabasePoolExhausted"),
])
def test_errors_are_named_without_changing_values(message: str, name: str) -> None:
    assert error_name(message) == name
