import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from cloudrca_backend.api import (
    ArtifactKind,
    JobRepository,
    create_app,
    incident_reviews_table,
)
from fastapi.testclient import TestClient
from sqlalchemy import update


def create_incident(client: TestClient, incident_id: str | None = None) -> str:
    job_id = client.post("/api/v1/analysis-jobs", json={"payload": {}}).json()["job_id"]
    payload = {"incident_id": incident_id or "incident-one", "severity": "high"}
    artifact = client.post(
        f"/api/v1/analysis-jobs/{job_id}/artifacts?kind=incident",
        json=payload,
    ).json()
    client.post(
        f"/api/v1/analysis-jobs/{job_id}/artifacts?kind=report",
        json={
            "incident_id": incident_id or "incident-one",
            "alternative_hypotheses": [{"summary": "Alternative"}],
            "remediations": [
                {
                    "kind": "mitigate",
                    "layer": "database",
                    "action": "Test remediation",
                    "rationale": "Test rationale",
                }
            ],
        },
    )
    return str(artifact["artifact_id"])


def test_save_retrieve_history_and_restart_persistence(tmp_path: Path) -> None:
    database = tmp_path / "reviews.sqlite3"
    client = TestClient(create_app(database))
    incident_id = create_incident(client)

    accepted = client.post(
        f"/api/v1/incidents/{incident_id}/reviews",
        json={"target": "root", "decision": "accepted"},
    )
    assert accepted.status_code == 201
    accepted_body = accepted.json()
    assert accepted_body["reviewer_name"] == "Test Admin"
    assert accepted_body["reviewer_id"] == "987654321"
    assert accepted_body["decision"] == "accepted"
    datetime.fromisoformat(accepted_body["timestamp"])

    rejected = client.post(
        f"/api/v1/incidents/{incident_id}/reviews",
        json={"target": "root", "decision": "rejected"},
    )
    assert rejected.status_code == 201

    restored = TestClient(create_app(database))
    independent = restored.get(f"/api/v1/incidents/{incident_id}/reviews")
    assert independent.status_code == 200
    target = independent.json()["targets"]["root"]
    assert target["latest"]["reviewer_name"] == "Test Admin"
    assert target["latest"]["decision"] == "rejected"
    assert [item["decision"] for item in target["history"]] == ["rejected", "accepted"]


def test_reviews_are_isolated_by_incident_and_target(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "reviews.sqlite3"))
    first = create_incident(client, "incident-one")
    second = create_incident(client, "incident-two")
    client.post(
        f"/api/v1/incidents/{first}/reviews",
        json={"target": "root", "decision": "accepted"},
    )
    client.post(
        f"/api/v1/incidents/{first}/reviews",
        json={"target": "alt-0", "decision": "rejected"},
    )

    first_reviews = client.get(f"/api/v1/incidents/{first}/reviews").json()["targets"]
    second_reviews = client.get(f"/api/v1/incidents/{second}/reviews").json()["targets"]
    assert set(first_reviews) == {"root", "alt-0"}
    assert second_reviews == {}


def test_invalid_reviews_and_unknown_incidents(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "reviews.sqlite3"))
    incident_id = create_incident(client)
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "root", "decision": "accepted", "reviewer_name": "forged"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "root", "decision": "maybe"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            "/api/v1/incidents/unknown/reviews",
            json={"target": "root", "decision": "accepted"},
        ).status_code
        == 404
    )
    assert client.get("/api/v1/incidents/unknown/reviews").status_code == 404


def test_clear_is_append_only_and_invalid_targets_are_rejected(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "reviews.sqlite3"))
    incident_id = create_incident(client)
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "root", "decision": "accepted"},
        ).status_code
        == 201
    )
    cleared = client.request(
        "DELETE",
        f"/api/v1/incidents/{incident_id}/reviews",
        params={"target": "root"},
    )
    assert cleared.status_code == 201
    target = client.get(f"/api/v1/incidents/{incident_id}/reviews").json()["targets"]["root"]
    assert target["latest"] is None
    assert [item["decision"] for item in target["history"]] == ["cleared", "accepted"]
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "not-a-review-target", "decision": "accepted"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "root"},
        ).status_code
        == 422
    )


def test_concurrent_submissions_are_preserved(tmp_path: Path) -> None:
    database = tmp_path / "reviews.sqlite3"
    setup = TestClient(create_app(database))
    incident_id = create_incident(setup)

    def submit(index: int) -> int:
        with TestClient(create_app(database)) as client:
            response = client.post(
                f"/api/v1/incidents/{incident_id}/reviews",
                json={
                    "target": "root",
                    "decision": "accepted" if index % 2 == 0 else "rejected",
                },
            )
            return response.status_code

    with ThreadPoolExecutor(max_workers=4) as executor:
        assert set(executor.map(submit, range(8))) == {201}
    history = (
        TestClient(create_app(database))
        .get(f"/api/v1/incidents/{incident_id}/reviews")
        .json()["targets"]["root"]["history"]
    )
    assert len(history) == 8


def test_existing_database_is_migrated_without_losing_data(tmp_path: Path) -> None:
    database = tmp_path / "existing.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE preserve (value TEXT NOT NULL)")
        connection.execute("INSERT INTO preserve VALUES ('keep')")
        connection.execute("CREATE TABLE schema_version (version INTEGER PRIMARY KEY)")
        connection.execute("INSERT INTO schema_version VALUES (2)")

    client = TestClient(create_app(database, jcode_ready=lambda: True, provider_ready=lambda: True))
    assert client.get("/readyz").json()["ready"] is True
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT value FROM preserve").fetchone() == ("keep",)
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='incident_reviews'"
        ).fetchone() == ("incident_reviews",)


def test_equal_timestamp_latest_uses_id_desc(tmp_path: Path) -> None:
    database = tmp_path / "equal-timestamps.sqlite3"
    repository = JobRepository(database)
    job = repository.create({})
    incident = repository.save_artifact(job.job_id, ArtifactKind.INCIDENT, {"incident_id": "incident-equal"})
    repository.save_artifact(
        job.job_id,
        ArtifactKind.REPORT,
        {"incident_id": "incident-equal", "alternative_hypotheses": [], "remediations": []},
    )
    from cloudrca_backend.auth import Principal, Role

    repository.save_review(incident.artifact_id, "root", Principal("1", "alice", "Alice", Role.ENGINEER), "accepted")
    repository.save_review(incident.artifact_id, "root", Principal("2", "bob", "Bob", Role.ENGINEER), "rejected")
    with repository.engine.begin() as connection:
        rows = connection.execute(
            incident_reviews_table.select().where(incident_reviews_table.c.incident_id == incident.artifact_id)
        ).fetchall()
        assert len(rows) == 2
        ordered = sorted(rows, key=lambda row: str(row.id))
        connection.execute(
            update(incident_reviews_table)
            .where(incident_reviews_table.c.id == ordered[0].id)
            .values(id="a", created_at="2026-01-01T00:00:00+00:00")
        )
        connection.execute(
            update(incident_reviews_table)
            .where(incident_reviews_table.c.id == ordered[1].id)
            .values(id="z", created_at="2026-01-01T00:00:00+00:00")
        )

    target = JobRepository(database).incident_reviews(incident.artifact_id)["root"]
    assert target.latest is not None
    assert target.latest.id == "z"
    assert [item.id for item in target.history] == ["z", "a"]


def test_review_target_boundaries(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "target-boundaries.sqlite3"))
    incident_id = create_incident(client)
    signature = '["mitigate","database","Test remediation","Test rationale"]'
    hash_a = 0x811C9DC5
    hash_b = 0x9E3779B9
    units: list[int] = []
    for character in signature:
        codepoint = ord(character)
        if codepoint > 0xFFFF:
            codepoint -= 0x10000
            units.extend((0xD800 + (codepoint >> 10), 0xDC00 + (codepoint & 0x3FF)))
        else:
            units.append(codepoint)
    for index, unit in enumerate(units):
        hash_a ^= unit
        hash_a = (hash_a * 0x01000193) & 0xFFFFFFFF
        hash_b ^= unit + index
        hash_b = (hash_b * 0x85EBCA6B) & 0xFFFFFFFF
    fix_target = f"fix-{hash_a:08x}-{hash_b:08x}-0"
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "alt-0", "decision": "accepted"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": fix_target, "decision": "accepted"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": f"alt-{('1' * 497)}", "decision": "accepted"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "fix-00000000-00000000-0", "decision": "accepted"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "alt-999", "decision": "accepted"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "alt-01", "decision": "accepted"},
        ).status_code
        == 422
    )
    assert (
        client.post(
            f"/api/v1/incidents/{incident_id}/reviews",
            json={"target": "root\n", "decision": "accepted"},
        ).status_code
        == 422
    )
