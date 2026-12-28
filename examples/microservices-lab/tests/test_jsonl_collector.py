import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from scripts.collect_jsonl import (
    CollectionInputError,
    CollectionResult,
    collect_records,
    parse_utc_timestamp,
    validate_record,
    write_jsonl_atomic,
)

WINDOW_START = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)
WINDOW_END = datetime(2026, 12, 13, 10, 2, 0, tzinfo=UTC)


def _log(
    *,
    timestamp: str,
    service: str,
    level: str = "INFO",
    event: str = "http_request_completed",
    request_id: str = "request-1",
    method: str = "POST",
    path: str = "/orders",
    status_code: int | None = 201,
    **fields: object,
) -> dict[str, object]:
    log: dict[str, object] = {
        "timestamp": timestamp,
        "service": service,
        "level": level,
        "request_id": request_id,
        "event": event,
        **fields,
    }
    if event in {"http_request_completed", "http_request_failed"}:
        log.update({"method": method, "path": path})
        if status_code is not None:
            log["status_code"] = status_code
    return log


def _write_logs(path: Path, logs: list[dict[str, object]]) -> Path:
    path.write_text(
        "".join(json.dumps(log) + "\n" for log in logs),
        encoding="utf-8",
    )
    return path


def _collect(path: Path, *, window_seconds: int = 60) -> CollectionResult:
    return collect_records(
        [path],
        scenario="sqlite-writer-contention",
        start=WINDOW_START,
        end=WINDOW_END,
        window_seconds=window_seconds,
    )


def test_converts_and_groups_requests_without_inventing_latency(tmp_path: Path) -> None:
    path = _write_logs(
        tmp_path / "services.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:05.000Z",
                service="gateway",
                request_id="healthy-1",
                status_code=201,
                source="gateway-terminal",
            ),
            _log(
                timestamp="2026-12-13T10:00:10.000Z",
                service="gateway",
                request_id="fault-1",
                status_code=503,
            ),
            _log(
                timestamp="2026-12-13T10:00:11.000Z",
                service="gateway",
                level="ERROR",
                event="orders_service_unavailable",
                request_id="fault-1",
                exception="Traceback (most recent call last):\nurllib.error.URLError: refused",
            ),
            _log(
                timestamp="2026-12-13T10:01:05.000Z",
                service="gateway",
                request_id="recovery-1",
                status_code=201,
            ),
        ],
    )

    result = _collect(path)

    summaries = [record for record in result.records if record["cloudrca_record"] == "app.request_summary"]
    errors = [record for record in result.records if record["cloudrca_record"] == "app.error"]
    assert len(summaries) == 2
    assert [record["request_count"] for record in summaries] == [2, 1]
    assert summaries[0]["error_5xx_count"] == 1
    assert summaries[0]["write_count"] == 2
    assert summaries[0]["observed_sources"] == ["gateway-terminal"]
    assert "p95_duration_ms" not in summaries[0]
    assert "max_duration_ms" not in summaries[0]
    assert len(errors) == 1
    assert errors[0]["request_id"] == "fault-1"
    assert errors[0]["service"] == "gateway"
    assert errors[0]["route"] == "/orders"
    assert errors[0]["method"] == "POST"
    assert errors[0]["status"] == 503
    assert errors[0]["reported_by"] == "application"
    assert errors[0]["source_file"] == "services.jsonl"
    assert result.ignored_non_request_events == 0


def test_calculates_latency_only_from_explicit_source_measurements(tmp_path: Path) -> None:
    durations = [float(value) for value in range(1, 20)] + [100.0]
    logs = [
        _log(
            timestamp=(WINDOW_START + timedelta(seconds=index + 1)).isoformat().replace("+00:00", "Z"),
            service="orders",
            request_id=f"request-{index}",
            duration_ms=duration,
        )
        for index, duration in enumerate(durations)
    ]
    path = _write_logs(tmp_path / "measured.jsonl", logs)

    summary = _collect(path).records[0]

    assert summary["p95_duration_ms"] == 19
    assert summary["max_duration_ms"] == 100


def test_exports_actual_pool_snapshots_without_changing_request_summaries(tmp_path: Path) -> None:
    path = _write_logs(
        tmp_path / "pool-snapshots.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:01Z",
                service="inventory",
                request_id="pool-fault-request",
                status_code=503,
            ),
            {
                "timestamp": "2026-12-13T10:00:02Z",
                "service": "inventory",
                "level": "INFO",
                "request_id": "-",
                "event": "database_pool_snapshot",
                "db_pool_size": 5,
                "db_pool_checked_out": 5,
                "db_pool_overflow": 0,
            },
        ],
    )

    result = _collect(path)

    summary = next(
        record for record in result.records if record["cloudrca_record"] == "app.request_summary"
    )
    snapshot = next(
        record for record in result.records if record["cloudrca_record"] == "app.pool_snapshot"
    )
    validate_record(snapshot)
    assert summary["request_count"] == 1
    assert summary["error_5xx_count"] == 1
    assert snapshot["service"] == "inventory"
    assert snapshot["db_pool_size"] == 5
    assert snapshot["db_pool_checked_out"] == 5
    assert snapshot["db_pool_overflow"] == 0
    assert snapshot["timestamp"] == "2026-12-13T10:00:02Z"
    assert snapshot["source"] == "synthetic-lab:sqlite-writer-contention"
    assert result.counts == {
        "app.request_summary": 1,
        "app.error": 1,
        "app.pool_snapshot": 1,
        "host.heartbeat": 0,
    }


@pytest.mark.parametrize(
    ("status_code", "expected_error_count"),
    [(404, 0), (409, 0), (500, 1)],
)
def test_status_derived_application_errors_are_only_for_5xx(
    tmp_path: Path,
    status_code: int,
    expected_error_count: int,
) -> None:
    path = _write_logs(
        tmp_path / f"status-{status_code}.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:01Z",
                service="orders",
                request_id=f"status-{status_code}",
                status_code=status_code,
            )
        ],
    )

    result = _collect(path)

    summary = next(
        record for record in result.records if record["cloudrca_record"] == "app.request_summary"
    )
    errors = [record for record in result.records if record["cloudrca_record"] == "app.error"]
    assert summary["request_count"] == 1
    assert summary["error_5xx_count"] == int(status_code >= 500)
    assert len(errors) == expected_error_count
    if expected_error_count:
        assert errors[0]["status"] == status_code


def test_explicit_error_log_is_preserved_for_a_4xx_response(tmp_path: Path) -> None:
    path = _write_logs(
        tmp_path / "explicit-409.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:01Z",
                service="orders",
                request_id="insufficient-stock",
                status_code=409,
            ),
            _log(
                timestamp="2026-12-13T10:00:02Z",
                service="orders",
                level="ERROR",
                event="order_rejected_insufficient_stock",
                request_id="insufficient-stock",
            ),
        ],
    )

    errors = [
        record
        for record in _collect(path).records
        if record["cloudrca_record"] == "app.error"
    ]

    assert len(errors) == 1
    assert errors[0]["status"] == 409


def test_summaries_are_grouped_by_service_and_time_bucket(tmp_path: Path) -> None:
    path = _write_logs(
        tmp_path / "multiple-services.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:01Z",
                service="gateway",
                request_id="gateway-1",
            ),
            _log(
                timestamp="2026-12-13T10:00:02Z",
                service="orders",
                request_id="orders-1",
            ),
        ],
    )

    summaries = [
        record
        for record in _collect(path).records
        if record["cloudrca_record"] == "app.request_summary"
    ]

    assert {record["service"] for record in summaries} == {"gateway", "orders"}
    assert all(record["request_count"] == 1 for record in summaries)


def test_generated_records_have_required_fields_and_stable_unique_ids(tmp_path: Path) -> None:
    path = _write_logs(
        tmp_path / "required.jsonl",
        [
            _log(timestamp="2026-12-13T10:00:01Z", service="orders", request_id="a"),
            _log(timestamp="2026-12-13T10:00:02Z", service="orders", request_id="b"),
            _log(
                timestamp="2026-12-13T10:00:03Z",
                service="orders",
                level="ERROR",
                event="inventory_service_error",
                request_id="c",
                exception="RuntimeError: upstream failed",
            ),
        ],
    )
    first = _collect(path)
    second = _collect(path)

    assert first.records == second.records
    event_ids = [record["event_id"] for record in first.records]
    assert len(event_ids) == len(set(event_ids))
    for record in first.records:
        validate_record(record)
        timestamp = record["timestamp"]
        assert isinstance(timestamp, str) and timestamp.endswith("Z")
        assert record["source"] == "synthetic-lab:sqlite-writer-contention"
        assert record["scenario"] == "sqlite-writer-contention"


def test_application_errors_are_not_mislabeled_as_database_reported(tmp_path: Path) -> None:
    path = _write_logs(
        tmp_path / "sqlite-error.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:01Z",
                service="orders",
                level="ERROR",
                event="order_persistence_failed",
                request_id="db-lock",
                exception="Traceback (most recent call last):\nsqlite3.OperationalError: database is locked",
            )
        ],
    )

    error = _collect(path).records[0]

    assert error["cloudrca_record"] == "app.error"
    assert error["reported_by"] == "application"
    assert error["error_class"] == "sqlite3.OperationalError"
    observed_exception = error["observed_exception"]
    assert isinstance(observed_exception, str) and "database is locked" in observed_exception


def test_in_window_application_error_is_valid_and_correlated_without_fabricated_records(
    tmp_path: Path,
) -> None:
    path = _write_logs(
        tmp_path / "application-errors.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:02Z",
                service="orders",
                request_id="request-with-error",
                status_code=503,
                duration_ms=120.5,
            ),
            _log(
                timestamp="2026-12-13T10:00:03Z",
                service="orders",
                level="ERROR",
                event="order_persistence_failed",
                request_id="request-with-error",
                method="POST",
                path="/orders",
                status_code=None,
                exception=(
                    "Traceback (most recent call last):\n"
                    "sqlite3.OperationalError: database is locked"
                ),
            ),
            _log(
                timestamp="2026-12-13T10:02:00Z",
                service="orders",
                level="ERROR",
                event="failure-outside-window",
                request_id="outside-window",
            ),
        ],
    )

    result = _collect(path)

    summary = next(
        record for record in result.records if record["cloudrca_record"] == "app.request_summary"
    )
    errors = [record for record in result.records if record["cloudrca_record"] == "app.error"]
    assert summary["request_count"] == 1
    assert summary["error_5xx_count"] == 1
    assert len(errors) == 1
    error = errors[0]
    validate_record(error)
    assert {
        "cloudrca_record",
        "timestamp",
        "source",
        "event_id",
        "instance_id",
        "reported_by",
        "service",
        "error_class",
        "message",
    }.issubset(error)
    assert error["reported_by"] == "application"
    assert error["error_class"] == "sqlite3.OperationalError"
    assert error["message"] == (
        "order_persistence_failed: sqlite3.OperationalError: database is locked"
    )
    assert error["request_id"] == "request-with-error"
    assert error["method"] == "POST"
    assert error["route"] == "/orders"
    assert error["status"] == 503
    assert error["source_file"] == "application-errors.jsonl"
    assert error["source_line"] == 2
    assert result.ignored_outside_window == 1
    assert result.counts == {
        "app.request_summary": 1,
        "app.error": 1,
        "app.pool_snapshot": 0,
        "host.heartbeat": 0,
    }


def test_http_request_failure_produces_error_and_unknown_status_stays_unknown(
    tmp_path: Path,
) -> None:
    path = _write_logs(
        tmp_path / "request-failure.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:01Z",
                service="orders",
                level="ERROR",
                event="http_request_failed",
                request_id="failed-request",
                status_code=None,
                exception="TimeoutError: upstream timed out",
            )
        ],
    )

    result = _collect(path)

    summary, error = result.records
    assert summary["cloudrca_record"] == "app.request_summary"
    assert summary["request_count"] == 1
    assert "error_5xx_count" not in summary
    assert error["cloudrca_record"] == "app.error"
    assert error["request_id"] == "failed-request"
    assert error["route"] == "/orders"
    assert error["method"] == "POST"
    assert "status" not in error


def test_malformed_lines_report_file_and_line_number(tmp_path: Path) -> None:
    path = tmp_path / "bad.jsonl"
    path.write_text(
        json.dumps(_log(timestamp="2026-12-13T10:00:01Z", service="orders")) + "\n"
        + "{not-json}\n",
        encoding="utf-8",
    )

    with pytest.raises(CollectionInputError, match=r"bad\.jsonl:2: invalid JSON"):
        _collect(path)


def test_duplicate_input_path_is_processed_once(tmp_path: Path) -> None:
    path = _write_logs(
        tmp_path / "duplicate.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:01Z",
                service="orders",
                level="ERROR",
                status_code=500,
                duration_ms=12.5,
            )
        ],
    )

    once = _collect(path)
    twice = collect_records(
        [path, path],
        scenario="sqlite-writer-contention",
        start=WINDOW_START,
        end=WINDOW_END,
    )

    assert twice.records == once.records
    assert twice.counts == once.counts
    assert twice.ignored_outside_window == once.ignored_outside_window
    assert twice.ignored_non_request_events == once.ignored_non_request_events


def test_distinct_input_files_with_identical_contents_are_both_processed(
    tmp_path: Path,
) -> None:
    log = _log(timestamp="2026-12-13T10:00:01Z", service="orders")
    first_path = _write_logs(tmp_path / "first.jsonl", [log])
    second_path = _write_logs(tmp_path / "second.jsonl", [log])

    result = collect_records(
        [first_path, second_path],
        scenario="sqlite-writer-contention",
        start=WINDOW_START,
        end=WINDOW_END,
    )

    assert result.counts["app.request_summary"] == 1
    summary = next(
        record for record in result.records if record["cloudrca_record"] == "app.request_summary"
    )
    assert summary["request_count"] == 2
    assert summary["source_files"] == ["first.jsonl", "second.jsonl"]


def test_exponent_overflow_in_input_field_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "overflow.jsonl"
    line = json.dumps(_log(timestamp="2026-12-13T10:00:01Z", service="orders"))
    path.write_text(line[:-1] + ',"duration_ms":1e999}\n', encoding="utf-8")

    with pytest.raises(CollectionInputError, match=r"overflow\.jsonl:1: invalid JSON"):
        _collect(path)


def test_nested_exponent_overflow_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "nested-overflow.jsonl"
    line = json.dumps(_log(timestamp="2026-12-13T10:00:01Z", service="orders"))
    path.write_text(line[:-1] + ',"metadata":{"values":[1e999]}}\n', encoding="utf-8")

    with pytest.raises(CollectionInputError, match=r"nested-overflow\.jsonl:1: invalid JSON"):
        _collect(path)


@pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
def test_nonstandard_json_constants_remain_rejected(
    tmp_path: Path,
    constant: str,
) -> None:
    path = tmp_path / "nonstandard.jsonl"
    line = json.dumps(_log(timestamp="2026-12-13T10:00:01Z", service="orders"))
    path.write_text(line[:-1] + f',"duration_ms":{constant}}}\n', encoding="utf-8")

    with pytest.raises(CollectionInputError, match=r"nonstandard\.jsonl:1: invalid JSON"):
        _collect(path)


def test_finite_numeric_values_are_accepted(tmp_path: Path) -> None:
    path = _write_logs(
        tmp_path / "finite.jsonl",
        [
            _log(
                timestamp="2026-12-13T10:00:01Z",
                service="orders",
                duration_ms=12.5,
            )
        ],
    )

    result = _collect(path)

    summary = next(
        record for record in result.records if record["cloudrca_record"] == "app.request_summary"
    )
    assert summary["p95_duration_ms"] == 12.5
    assert summary["max_duration_ms"] == 12.5


def test_empty_input_writes_an_empty_jsonl_file(tmp_path: Path) -> None:
    input_path = tmp_path / "empty.jsonl"
    input_path.write_text("", encoding="utf-8")
    result = _collect(input_path)
    output_path = tmp_path / "new" / "empty-export.jsonl"

    written = write_jsonl_atomic(output_path, result.records, [input_path])

    assert written == output_path.resolve()
    assert written.read_text(encoding="utf-8") == ""
    assert result.counts == {
        "app.request_summary": 0,
        "app.error": 0,
        "app.pool_snapshot": 0,
        "host.heartbeat": 0,
    }


def test_jsonl_output_is_one_valid_record_per_line(tmp_path: Path) -> None:
    input_path = _write_logs(
        tmp_path / "output-source.jsonl",
        [_log(timestamp="2026-12-13T10:00:01Z", service="inventory")],
    )
    records = _collect(input_path).records

    output = write_jsonl_atomic(tmp_path / "nested" / "export.jsonl", records, [input_path])
    lines = output.read_text(encoding="utf-8").splitlines()

    assert len(lines) == len(records)
    assert all(isinstance(json.loads(line), dict) for line in lines)
    assert not list(output.parent.glob("*.tmp"))


def test_timestamp_without_timezone_is_rejected() -> None:
    with pytest.raises(ValueError, match="UTC offset"):
        parse_utc_timestamp("2026-12-13T10:00:00")


def test_request_summary_validator_rejects_invalid_counts() -> None:
    record: dict[str, object] = {
        "cloudrca_record": "app.request_summary",
        "timestamp": "2026-12-13T10:00:00Z",
        "source": "synthetic-lab:test",
        "event_id": "lab-test",
        "service": "orders",
        "instance_id": "local:host",
        "window_seconds": 60,
        "request_count": 1,
        "error_5xx_count": 2,
    }

    with pytest.raises(ValueError, match="cannot exceed request_count"):
        validate_record(record)
