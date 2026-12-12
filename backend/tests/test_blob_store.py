import io
import json
from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend.api import ArtifactKind, JobRepository, create_app
from cloudrca_backend.blob_store import S3BlobStore, blob_store_from_env
from fastapi.testclient import TestClient
from sqlalchemy import text

DATASET = b'{"time": "2026-10-30T10:00:00+00:00", "object_type": "node", "instance": "vm-1", "kpi_key": "cpu", "cpu": 1}\n'


class MemoryBlobs:
    """In-memory stand-in for S3."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[bytes, str]] = {}

    def put(self, key: str, content: bytes, content_type: str) -> None:
        self.objects[key] = (content, content_type)

    def get(self, key: str) -> bytes:
        return self.objects[key][0]


def test_dataset_file_goes_to_object_storage_and_reads_back(tmp_path: Path) -> None:
    blobs = MemoryBlobs()
    repository = JobRepository(tmp_path / "jobs.sqlite3", blobs)

    dataset = repository.create_dataset("logs.jsonl", DATASET, None)

    assert blobs.objects[f"datasets/{dataset.dataset_id}"][0] == DATASET
    with repository.engine.connect() as connection:
        stored = connection.execute(text("select content from datasets")).scalar()
    assert bytes(stored) == b""  # only metadata stays in the database
    assert repository.dataset_content(dataset.dataset_id) == ("logs.jsonl", DATASET)


def test_without_object_storage_files_stay_in_the_database(tmp_path: Path) -> None:
    repository = JobRepository(tmp_path / "jobs.sqlite3")
    dataset = repository.create_dataset("logs.jsonl", DATASET, None)
    assert repository.dataset_content(dataset.dataset_id) == ("logs.jsonl", DATASET)


def test_reports_are_archived_and_other_artifacts_are_not(tmp_path: Path) -> None:
    blobs = MemoryBlobs()
    repository = JobRepository(tmp_path / "jobs.sqlite3", blobs)
    job = repository.create({})

    repository.save_artifacts(job.job_id, ((ArtifactKind.REPORT, {"root_cause": "cpu"}), (ArtifactKind.FINDING, {"x": 1})))

    reports = [key for key in blobs.objects if key.startswith(f"reports/{job.job_id}/")]
    assert len(reports) == 1 and len(blobs.objects) == 1
    content, content_type = blobs.objects[reports[0]]
    assert json.loads(content) == {"root_cause": "cpu"} and content_type == "application/json"


def test_upload_through_the_api_lands_in_object_storage(tmp_path: Path) -> None:
    blobs = MemoryBlobs()
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", blobs=blobs))

    response = client.post("/api/v1/datasets", files={"file": ("logs.jsonl", DATASET)})

    assert response.status_code == 201
    assert f"datasets/{response.json()['dataset_id']}" in blobs.objects


class FakeS3:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def put_object(self, **kwargs: Any) -> None:
        self.calls.append(("put_object", kwargs))

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(("get_object", kwargs))
        return {"Body": io.BytesIO(b"data")}


def test_s3_blob_store_calls() -> None:
    s3 = FakeS3()
    store = S3BlobStore("bucket-1", client=s3)

    store.put("datasets/a", b"data", "application/octet-stream")
    assert store.get("datasets/a") == b"data"
    assert s3.calls == [
        ("put_object", {"Bucket": "bucket-1", "Key": "datasets/a", "Body": b"data", "ContentType": "application/octet-stream"}),
        ("get_object", {"Bucket": "bucket-1", "Key": "datasets/a"}),
    ]


def test_blob_store_is_off_without_a_bucket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CLOUDRCA_BLOB_BUCKET", raising=False)
    assert blob_store_from_env() is None
