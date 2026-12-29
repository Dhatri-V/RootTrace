import json
from pathlib import Path
from typing import Any

from cloudrca_backend.api import AnalysisResult, ArtifactKind, JobRepository, JobStatus, create_app
from cloudrca_backend.job_queue import QueuedJob, SqsJobQueue
from cloudrca_backend.worker import INTERRUPTED, process, run_worker
from fastapi.testclient import TestClient
from sqlalchemy import text


class MemoryQueue:
    """In-memory stand-in for SQS: records sends and hands them back to the worker."""

    def __init__(self, fail_send: bool = False) -> None:
        self.fail_send, self.sent, self.deleted, self.pending = fail_send, [], [], []  # type: ignore[var-annotated]
        self.released: list[str] = []

    def send(self, job_id: str) -> None:
        if self.fail_send:
            raise ConnectionError("queue down")
        self.sent.append(job_id)
        self.pending.append(QueuedJob(job_id=job_id, receipt=f"r-{job_id}", receive_count=1))

    def receive(self, wait_seconds: int) -> tuple[QueuedJob, ...]:
        jobs, self.pending = tuple(self.pending), []
        return jobs

    def delete(self, receipt: str) -> None:
        self.deleted.append(receipt)

    def release(self, receipt: str) -> None:
        self.released.append(receipt)

    def ready(self) -> bool:
        return True


def finding_runner(payload: dict[str, object]) -> AnalysisResult:
    return AnalysisResult(artifacts=((ArtifactKind.FINDING, {"from": "worker"}),))


def test_queue_mode_api_only_enqueues_and_worker_completes_the_job(tmp_path: Path) -> None:
    database, queue = tmp_path / "api.sqlite3", MemoryQueue()
    client = TestClient(create_app(database, runner=finding_runner, queue=queue))
    assert client.get("/readyz").json() == {"ready": True, "database": True, "queue": True}

    job = client.post("/api/v1/analysis-jobs", json={"payload": {"source": "test"}}).json()
    assert queue.sent == [job["job_id"]]
    assert client.get(f"/api/v1/analysis-jobs/{job['job_id']}").json()["status"] == "queued"  # the API did not run it

    calls = iter([False, False, True])  # loop check, check after receiving, loop check
    run_worker(JobRepository(database), finding_runner, queue, lambda: next(calls), wait_seconds=0)
    assert client.get(f"/api/v1/analysis-jobs/{job['job_id']}").json()["status"] == "completed"
    assert client.get(f"/api/v1/analysis-jobs/{job['job_id']}/artifacts").json()[0]["payload"] == {"from": "worker"}
    assert queue.deleted == [f"r-{job['job_id']}"]


def test_queue_failure_cancels_the_job_so_it_can_be_retried(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "api.sqlite3", queue=MemoryQueue(fail_send=True)))
    response = client.post("/api/v1/analysis-jobs", json={})
    assert response.status_code == 503
    repository = JobRepository(tmp_path / "api.sqlite3")
    with repository.engine.connect() as connection:
        status, error = connection.execute(text("SELECT status, error FROM analysis_jobs")).one()
    assert status == "cancelled" and "retry" in error


def test_redelivered_running_job_is_marked_failed_not_run_twice(tmp_path: Path) -> None:
    repository, queue = JobRepository(tmp_path / "api.sqlite3"), MemoryQueue()
    job = repository.create({})
    repository.transition(job.job_id, JobStatus.RUNNING)  # a worker took it, then died
    ran = []
    process(QueuedJob(job.job_id, "r1", receive_count=2), repository, lambda payload: ran.append(1) or finding_runner(payload), queue)
    stored = repository.get(job.job_id)
    assert stored is not None and stored.status is JobStatus.FAILED and stored.error == INTERRUPTED
    assert ran == [] and queue.deleted == ["r1"]


def test_job_received_after_stop_is_handed_back_not_run(tmp_path: Path) -> None:
    repository, queue = JobRepository(tmp_path / "api.sqlite3"), MemoryQueue()
    job = repository.create({})
    queue.send(job.job_id)
    calls = iter([False, True, True])  # loop check, then stop arrives during the long poll
    run_worker(repository, finding_runner, queue, lambda: next(calls), wait_seconds=0)
    stored = repository.get(job.job_id)
    assert stored is not None and stored.status is JobStatus.QUEUED
    assert queue.released == [f"r-{job.job_id}"] and queue.deleted == []


def test_malformed_message_is_dropped(tmp_path: Path) -> None:
    queue = MemoryQueue()
    process(QueuedJob("", "bad", receive_count=1), JobRepository(tmp_path / "api.sqlite3"), finding_runner, queue)
    assert queue.deleted == ["bad"]


class FakeSqs:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def send_message(self, **kwargs: Any) -> None:
        self.calls.append(("send", kwargs))

    def receive_message(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("receive", kwargs))
        return {"Messages": [
            {"Body": json.dumps({"job_id": "j1"}), "ReceiptHandle": "h1", "Attributes": {"ApproximateReceiveCount": "3"}},
            {"Body": "not json", "ReceiptHandle": "h2"},
        ]}

    def delete_message(self, **kwargs: Any) -> None:
        self.calls.append(("delete", kwargs))

    def change_message_visibility(self, **kwargs: Any) -> None:
        self.calls.append(("visibility", kwargs))

    def get_queue_attributes(self, **kwargs: Any) -> None:
        raise ConnectionError("no network")


def test_sqs_queue_sends_only_the_job_id_and_parses_messages() -> None:
    client = FakeSqs()
    queue = SqsJobQueue("https://sqs.example/q", client=client)
    queue.send("j1")
    assert client.calls[0] == ("send", {"QueueUrl": "https://sqs.example/q", "MessageBody": '{"job_id": "j1"}'})
    assert queue.receive(5) == (QueuedJob("j1", "h1", 3), QueuedJob("", "h2", 1))
    queue.delete("h1")
    assert client.calls[-1] == ("delete", {"QueueUrl": "https://sqs.example/q", "ReceiptHandle": "h1"})
    queue.release("h1")
    assert client.calls[-1] == ("visibility", {"QueueUrl": "https://sqs.example/q", "ReceiptHandle": "h1", "VisibilityTimeout": 0})
    assert queue.ready() is False

def test_worker_deployment_evidence_without_llm(tmp_path: Path) -> None:
    from cloudrca_backend.pipeline import build_production_pipeline

    db = tmp_path / "api.sqlite3"
    queue = MemoryQueue()
    from secrets import token_urlsafe

    key = token_urlsafe()
    client = TestClient(create_app(db, queue=queue, ingest_keys={"demo": key}))
    client.headers["X-API-Key"] = key
    samples = Path("config/samples")
    for line in (samples / "deployments.jsonl").read_text().splitlines():
        assert client.post("/api/v1/deployments", json=json.loads(line)).status_code == 200
    content = (samples / "deployment_errors.jsonl").read_bytes()
    dataset = client.post("/api/v1/datasets", files={"file": ("demo.jsonl", content)}).json()
    client.post(f"/api/v1/datasets/{dataset['dataset_id']}/analysis")
    repo = JobRepository(db)
    runner = build_production_pipeline(repo.dataset_content, {}, deployment_lookup=repo.latest_deployment)
    process(queue.pending[0], repo, runner, queue)
    incident = client.get("/api/v1/incidents").json()["items"][0]["payload"]
    assert incident["analysis_outcome"] == "not_analyzed"
    match = incident["deployment_evidence"]["matches"][0]
    assert match["service"] == "orders" and match["elapsed_seconds"] == 240
    assert match["comparison"] == "Source diff unavailable"
