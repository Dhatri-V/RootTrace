from pathlib import Path

import pytest
from cloudrca_backend.api import AnalysisResult, ArtifactKind, JobRepository, JobStatus, create_app
from fastapi.testclient import TestClient


def fix_client(tmp_path: Path, actions: list[str]) -> tuple[TestClient, str, str]:
    report = {
        "incident_id": "incident-1",
        "remediations": [{"action": action, "kind": "fix", "layer": "database", "rationale": "demo"} for action in actions],
    }

    def runner(_payload: dict[str, object]) -> AnalysisResult:
        return AnalysisResult(
            artifacts=(
                (ArtifactKind.INCIDENT, {"incident_id": "incident-1"}),
                (ArtifactKind.REPORT, report),
            )
        )

    client = TestClient(create_app(tmp_path / "fixes.sqlite3", runner))
    job = client.post("/api/v1/analysis-jobs", json={}).json()
    incident_id = client.get("/api/v1/incidents").json()["items"][0]["artifact_id"]
    return client, job["job_id"], incident_id


def test_jobs_artifacts_uploads_and_restart_persistence(tmp_path: Path) -> None:
    database = tmp_path / "api.sqlite3"
    client = TestClient(create_app(database, jcode_ready=lambda: True, provider_ready=lambda: True))
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"ready": True, "database": True, "jcode": True, "provider": True}
    job_id = client.post("/api/v1/analysis-jobs", json={"payload": {"source": "test"}}).json()["job_id"]
    stored = TestClient(create_app(database)).get(f"/api/v1/analysis-jobs/{job_id}").json()
    assert stored["payload"] == {"source": "test"}
    assert stored["status"] == "completed"
    for kind in ("event", "finding", "incident", "graph", "report"):
        assert client.post(f"/api/v1/analysis-jobs/{job_id}/artifacts?kind={kind}", json={"kind": kind}).status_code == 201
    uploaded = client.post(
        f"/api/v1/analysis-jobs/{job_id}/uploads?filename=logs.txt&content_type=text/plain", content=b"safe logs"
    ).json()
    restored = TestClient(create_app(database))
    assert restored.get(f"/api/v1/analysis-jobs/{job_id}/artifacts").status_code == 200
    download = restored.get(f"/api/v1/analysis-jobs/{job_id}/uploads/{uploaded['upload_id']}")
    assert download.content == b"safe logs"
    assert download.headers["content-type"] == "text/plain; charset=utf-8"


def test_runner_partial_and_readiness_are_safe(tmp_path: Path) -> None:
    database = tmp_path / "api.sqlite3"

    def runner(payload: dict[str, object]) -> AnalysisResult:
        return AnalysisResult(JobStatus.PARTIAL, ((ArtifactKind.FINDING, {"safe": True}),))

    client = TestClient(create_app(database, runner, jcode_ready=lambda: False, provider_ready=lambda: True))
    assert client.get("/readyz").json() == {"ready": False, "database": True, "jcode": False, "provider": True}
    job = client.post("/api/v1/analysis-jobs", json={}).json()
    assert client.get(f"/api/v1/analysis-jobs/{job['job_id']}").json()["status"] == "partial"
    assert client.get(f"/api/v1/analysis-jobs/{job['job_id']}/artifacts").json()[0]["kind"] == "finding"


def test_job_transitions_are_valid(tmp_path: Path) -> None:
    repository = JobRepository(tmp_path / "api.sqlite3")
    job = repository.create({})
    repository.transition(job.job_id, JobStatus.RUNNING)
    assert repository.transition(job.job_id, JobStatus.FAILED, "safe failure").status is JobStatus.FAILED
    try:
        repository.transition(job.job_id, JobStatus.RUNNING)
    except ValueError as error:
        assert "invalid transition" in str(error)
    else:
        raise AssertionError("terminal jobs cannot resume")


def test_dataset_upload_validation_and_idempotent_analysis(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "api.sqlite3"))
    invalid = client.post("/api/v1/datasets", files={"file": ("bad.txt", b"no", "text/plain")})
    assert invalid.status_code == 422
    headers = {"Idempotency-Key": "dataset-1"}
    dataset = client.post("/api/v1/datasets", files={"file": ("events.json", b'{"event":"ok"}', "application/json")}, headers=headers).json()
    assert client.get(f"/api/v1/datasets/{dataset['dataset_id']}/validation").json()["valid"] is True
    analysis_headers = {"Idempotency-Key": "analysis-1"}
    first = client.post(f"/api/v1/datasets/{dataset['dataset_id']}/analysis", headers=analysis_headers).json()
    second = client.post(f"/api/v1/datasets/{dataset['dataset_id']}/analysis", headers=analysis_headers).json()
    assert first["job_id"] == second["job_id"]


def test_dashboard_queries_filter_paginate_and_publish_openapi(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "api.sqlite3"))
    job_id = client.post("/api/v1/analysis-jobs", json={}).json()["job_id"]
    first = client.post(
        f"/api/v1/analysis-jobs/{job_id}/artifacts?kind=incident",
        json={"severity": "high", "status": "open", "layer": "vm", "timestamp": "2026-01-01T00:00:00Z"},
    ).json()
    client.post(f"/api/v1/analysis-jobs/{job_id}/artifacts?kind=incident", json={"severity": "low"})
    page = client.get("/api/v1/incidents?severity=high&layer=vm&limit=1").json()
    assert page["total"] == 1 and page["items"][0]["artifact_id"] == first["artifact_id"]
    assert client.get("/api/v1/incidents?severity=critical").json()["items"] == []
    assert client.get("/api/v1/graphs/missing").status_code == 404
    assert "/api/v1/incidents" in client.get("/openapi.json").json()["paths"]


def test_fix_execution_requires_approval_and_allowlisted_action(tmp_path: Path) -> None:
    client, job_id, incident_id = fix_client(tmp_path, ["restart demo container", "run arbitrary shell command"])
    execution_url = f"/api/v1/incidents/{incident_id}/fixes/0/execute"
    assert client.post(execution_url).status_code == 409

    approval_url = f"/api/v1/incidents/{incident_id}/fixes"
    assert client.post(f"{approval_url}/0/approval", json={"approved": True}).status_code == 201
    result = client.post(execution_url)
    assert result.status_code == 201
    assert result.json()["kind"] == "fix_execution"
    payload = result.json()["payload"]
    assert {key: value for key, value in payload.items() if key != "executed_at"} == {
        "incident_id": "incident-1",
        "fix_index": 0,
        "action_id": "restart_demo_container",
        "action": "restart demo container",
        "simulated": True,
        "metric": "container_health",
        "metric_before": 0,
        "metric_after": 1,
        "recovery_status": "recovered",
        "recovered": True,
    }
    assert payload["executed_at"]

    assert client.post(f"{approval_url}/1/approval", json={"approved": True}).status_code == 201
    refused = client.post(f"/api/v1/incidents/{incident_id}/fixes/1/execute")
    assert refused.status_code == 422
    assert [item["kind"] for item in client.get(f"/api/v1/analysis-jobs/{job_id}/artifacts").json()].count("fix_execution") == 1


def test_fix_execution_records_failed_metric_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cloudrca_backend.api import DemoSandbox

    def skip_execution(_sandbox: DemoSandbox, _action_id: str, _metric: str, _target: int) -> None:
        return None

    monkeypatch.setattr(DemoSandbox, "execute", skip_execution)
    client, _job_id, incident_id = fix_client(tmp_path, ["restart demo container"])
    prefix = f"/api/v1/incidents/{incident_id}/fixes/0"
    assert client.post(f"{prefix}/approval", json={"approved": True}).status_code == 201
    result = client.post(f"{prefix}/execute")
    assert result.status_code == 201
    assert result.json()["payload"]["metric_before"] == 0
    assert result.json()["payload"]["metric_after"] == 0
    assert result.json()["payload"]["recovery_status"] == "not_recovered"
    assert result.json()["payload"]["recovered"] is False
