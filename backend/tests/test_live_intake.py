"""Live log intake: keys, limits, duplicates, and when an analysis starts by itself."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend.api import AnalysisResult, JobRepository, create_app
from cloudrca_backend.live_intake import MAX_BATCH_BYTES, MAX_BATCH_RECORDS, load_intake_keys
from cloudrca_backend.settings import SettingsError
from fastapi.testclient import TestClient

KEYS = {"shop": "shop-test-key-0001", "billing": "billing-test-key-02"}
START = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)


class Lab:
    def __init__(self, tmp_path: Path, keys: dict[str, str] | None = KEYS) -> None:
        self.now, self.jobs = START, []
        self.database = tmp_path / "live.sqlite3"
        self.client = TestClient(create_app(self.database, self._run, ingest_keys=keys, clock=lambda: self.now))

    def _run(self, payload: dict[str, object]) -> AnalysisResult:
        self.jobs.append(payload)
        return AnalysisResult()

    def send(self, records: list[Any], key: str | None = KEYS["shop"]) -> Any:
        return self.client.post("/api/v1/logs", json={"records": records}, headers={"X-API-Key": key} if key else {})

    def lines(self, job: int) -> int:
        stored = JobRepository(self.database).dataset_content(str(self.jobs[job]["dataset_id"]))
        assert stored is not None
        return len(stored[1].splitlines())


def record(number: int, level: str = "ERROR") -> dict[str, object]:
    return {
        "cloudrca_record": "app.error", "schema_version": "1.0", "source": "test:shop", "event_id": f"r{number}",
        "timestamp": (START + timedelta(seconds=number)).isoformat(), "service": "orders", "level": level,
        "reported_by": "application", "instance_id": "local:test", "error_class": "ValueError", "message": f"request {number} failed",
    }


@pytest.fixture
def lab(tmp_path: Path) -> Lab:
    return Lab(tmp_path)


def test_missing_or_wrong_keys_are_refused(lab: Lab, tmp_path: Path) -> None:
    assert lab.send([record(1)], None).status_code == 401
    assert lab.send([record(1)], "wrong-key-wrong-key").status_code == 401
    assert Lab(tmp_path / "closed", None).send([record(1)]).status_code == 401  # closed until a key is set


def test_rising_errors_start_one_analysis_with_the_earlier_logs(lab: Lab) -> None:
    assert lab.send([record(1, "INFO"), record(2), record(3)]).json()["analysis_job_id"] is None
    answer = lab.send([record(4)])
    assert answer.status_code == 202 and answer.json()["analysis_job_id"]
    assert len(lab.jobs) == 1 and lab.lines(0) == 4
    assert lab.send([record(n) for n in range(5, 12)]).json()["analysis_job_id"] is None  # cool-down
    lab.now += timedelta(minutes=6)
    assert lab.send([record(n) for n in range(20, 23)]).json()["analysis_job_id"]
    assert len(lab.jobs) == 2


def test_the_same_batch_twice_counts_once(lab: Lab) -> None:
    batch = [record(1), record(2)]
    assert lab.send(batch).json() == {"accepted": 2, "duplicates": 0, "rejected": 0, "analysis_job_id": None}
    assert lab.send(batch).json() == {"accepted": 0, "duplicates": 2, "rejected": 0, "analysis_job_id": None}
    assert lab.jobs == []


def test_old_errors_and_other_apps_do_not_add_up(lab: Lab) -> None:
    lab.send([record(1), record(2)])
    assert lab.send([record(3)], KEYS["billing"]).json()["analysis_job_id"] is None
    lab.now += timedelta(seconds=61)
    assert lab.send([record(4)]).json()["analysis_job_id"] is None


def test_unreadable_and_oversized_batches_are_refused(lab: Lab) -> None:
    assert lab.send([{"nothing": "useful"}, record(1)]).json()["rejected"] == 1
    assert lab.send([]).status_code == 422
    assert lab.send(["text"]).status_code == 422
    assert lab.send([{}] * (MAX_BATCH_RECORDS + 1)).status_code == 422
    assert lab.send([{"message": "x" * MAX_BATCH_BYTES}]).status_code == 413


def test_key_setting_is_checked_without_showing_the_key() -> None:
    assert load_intake_keys({}) == {}
    assert load_intake_keys({"CLOUDRCA_INGEST_KEYS": "shop:shop-test-key-0001, billing:billing-test-key-02"}) == KEYS
    for bad in ("shop:short", "shop-test-key-0001", "a:shop-test-key-0001,b:shop-test-key-0001"):
        with pytest.raises(SettingsError) as problem:
            load_intake_keys({"CLOUDRCA_INGEST_KEYS": bad})
        assert bad not in str(problem.value)
