from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import re
import shutil
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NoReturn, Sequence

Record = dict[str, object]
_SCENARIO_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REQUEST_EVENTS = {"http_request_completed", "http_request_failed"}
_POOL_SNAPSHOT_EVENT = "database_pool_snapshot"
_POOL_MEASURES = ("db_pool_size", "db_pool_checked_out", "db_pool_overflow")
_ERROR_LEVELS = {"WARNING", "WARN", "ERROR", "CRITICAL"}
_WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_SUMMARY_MEASURES = ("p95_duration_ms", "max_duration_ms")
_COMMON_LOG_FIELDS = {
    "timestamp",
    "service",
    "level",
    "request_id",
    "event",
    "method",
    "path",
    "route",
    "status",
    "status_code",
    "duration_ms",
    "exception",
    "source",
    *_POOL_MEASURES,
}


class CollectionInputError(ValueError):
    def __init__(self, errors: Sequence[str]) -> None:
        self.errors = tuple(errors)
        super().__init__("\n".join(self.errors))


@dataclass(frozen=True)
class LogEntry:
    path: Path
    line_number: int
    raw: dict[str, object]
    timestamp: datetime
    service: str
    level: str
    event: str
    observed_source: str | None
    request_id: str | None
    method: str | None = None
    route: str | None = None
    status_code: int | None = None
    duration_ms: float | None = None


@dataclass(frozen=True)
class CollectionResult:
    records: list[Record]
    counts: dict[str, int]
    ignored_non_request_events: int
    ignored_outside_window: int
    host_snapshot_note: str | None = None


def parse_utc_timestamp(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as error:
        raise ValueError(f"invalid ISO-8601 timestamp: {value!r}") from error
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamps must include a UTC offset or Z suffix")
    return parsed.astimezone(UTC)


def _format_timestamp(value: datetime) -> str:
    utc_value = value.astimezone(UTC)
    if utc_value.microsecond == 0:
        timespec = "seconds"
    elif utc_value.microsecond % 1000 == 0:
        timespec = "milliseconds"
    else:
        timespec = "microseconds"
    return utc_value.isoformat(timespec=timespec).replace("+00:00", "Z")


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"invalid JSON numeric constant {value}")


def _parse_finite_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed):
        raise ValueError(f"non-finite JSON number {value}")
    return parsed


def _optional_text(raw: dict[str, object], key: str) -> str | None:
    value = raw.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{key} must be a string")
    return value


def _optional_status(raw: dict[str, object]) -> int | None:
    value = raw.get("status_code", raw.get("status"))
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or not 100 <= value <= 599:
        raise ValueError("status_code must be an integer from 100 to 599")
    return value


def _optional_pool_count(raw: dict[str, object], key: str) -> int | None:
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{key} must be a non-negative integer")
    return value


def _optional_duration(raw: dict[str, object]) -> float | None:
    value = raw.get("duration_ms")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("duration_ms must be a non-negative number")
    try:
        duration = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError("duration_ms must be a finite non-negative number") from error
    if not math.isfinite(duration) or duration < 0:
        raise ValueError("duration_ms must be a finite non-negative number")
    return duration


def _parse_log_entry(path: Path, line_number: int, text: str) -> LogEntry:
    try:
        value = json.loads(
            text,
            parse_constant=_reject_json_constant,
            parse_float=_parse_finite_float,
        )
    except (json.JSONDecodeError, ValueError) as error:
        raise ValueError(f"invalid JSON: {error}") from error
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ValueError("each JSONL line must contain a JSON object")
    raw: dict[str, object] = value

    timestamp = raw.get("timestamp")
    service = raw.get("service")
    level = raw.get("level")
    event = raw.get("event")
    if not isinstance(timestamp, str) or not timestamp:
        raise ValueError("timestamp must be a non-empty ISO-8601 string")
    if not isinstance(service, str) or not service:
        raise ValueError("service must be a non-empty string")
    if not isinstance(level, str) or not level:
        raise ValueError("level must be a non-empty string")
    if not isinstance(event, str) or not event:
        raise ValueError("event must be a non-empty string")
    if len(service) > 256:
        raise ValueError("service exceeds the RootTrace record limit of 256 characters")
    parsed_timestamp = parse_utc_timestamp(timestamp)

    observed_source = _optional_text(raw, "source")
    request_id = _optional_text(raw, "request_id")
    if request_id in {"", "-"}:
        request_id = None
    if request_id is not None and len(request_id) > 256:
        raise ValueError("request_id exceeds the RootTrace record limit of 256 characters")

    method: str | None = None
    route: str | None = None
    status_code = _optional_status(raw)
    duration_ms: float | None = None
    if event in _REQUEST_EVENTS:
        method = _optional_text(raw, "method")
        route = _optional_text(raw, "path") or _optional_text(raw, "route")
        if not method:
            raise ValueError(f"{event} requires a non-empty method")
        if not route:
            raise ValueError(f"{event} requires a non-empty path or route")
        if len(method) > 256 or len(route) > 256:
            raise ValueError("method and route must not exceed 256 characters")
        if event == "http_request_completed" and status_code is None:
            raise ValueError("http_request_completed requires status_code")
        duration_ms = _optional_duration(raw)
        if event == "http_request_failed":
            _optional_text(raw, "exception")
    elif event == _POOL_SNAPSHOT_EVENT:
        pool_values = {
            key: _optional_pool_count(raw, key)
            for key in _POOL_MEASURES
        }
        if all(value is None for value in pool_values.values()):
            raise ValueError("database_pool_snapshot requires at least one pool measurement")
        pool_size = pool_values["db_pool_size"]
        checked_out = pool_values["db_pool_checked_out"]
        overflow = pool_values["db_pool_overflow"]
        if (
            pool_size is not None
            and checked_out is not None
            and overflow is not None
            and checked_out > pool_size + overflow
        ):
            raise ValueError("db_pool_checked_out cannot exceed db_pool_size + db_pool_overflow")
    elif level.upper() in _ERROR_LEVELS:
        method = _optional_text(raw, "method")
        route = _optional_text(raw, "route") or _optional_text(raw, "path")
        if (method is not None and len(method) > 256) or (
            route is not None and len(route) > 256
        ):
            raise ValueError("method and route must not exceed 256 characters")
        duration_ms = _optional_duration(raw)
        _optional_text(raw, "exception")

    return LogEntry(
        path=path,
        line_number=line_number,
        raw=raw,
        timestamp=parsed_timestamp,
        service=service,
        level=level,
        event=event,
        observed_source=observed_source,
        request_id=request_id,
        method=method,
        route=route,
        status_code=status_code,
        duration_ms=duration_ms,
    )


def _read_logs(paths: Sequence[Path]) -> list[LogEntry]:
    entries: list[LogEntry] = []
    errors: list[str] = []
    seen_paths: set[Path] = set()
    if not paths:
        raise CollectionInputError(["at least one --logs file is required"])

    for supplied_path in paths:
        try:
            path = supplied_path.expanduser().resolve(strict=True)
        except OSError as error:
            errors.append(f"{supplied_path}: cannot resolve input file: {error}")
            continue
        if path in seen_paths:
            continue
        seen_paths.add(path)
        if not path.is_file():
            errors.append(f"{path}: input path is not a regular file")
            continue
        try:
            with path.open("rb") as input_file:
                for line_number, raw_line in enumerate(input_file, start=1):
                    try:
                        encoding = "utf-8-sig" if line_number == 1 else "utf-8"
                        line = raw_line.decode(encoding).strip()
                    except UnicodeDecodeError as error:
                        errors.append(
                            f"{path}:{line_number}: invalid UTF-8 input: {error}"
                        )
                        continue
                    if not line:
                        errors.append(f"{path}:{line_number}: blank lines are not valid JSONL records")
                        continue
                    try:
                        entries.append(_parse_log_entry(path, line_number, line))
                    except ValueError as error:
                        errors.append(f"{path}:{line_number}: {error}")
        except OSError as error:
            errors.append(f"{path}: cannot read input file: {error}")

    if errors:
        raise CollectionInputError(errors)
    return entries


def _validate_text(record: Record, field: str, *, maximum: int = 256) -> str:
    value = record.get(field)
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ValueError(f"{field} must be a non-empty string of at most {maximum} characters")
    return value


def _validate_count(value: object, field: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"{field} must be an integer greater than or equal to {minimum}")
    return value


def _validate_measure(value: object, field: str) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a non-negative number")
    try:
        measure = float(value)
    except (OverflowError, ValueError) as error:
        raise ValueError(f"{field} must be a finite non-negative number") from error
    if not math.isfinite(measure) or value < 0:
        raise ValueError(f"{field} must be a finite non-negative number")


def validate_record(record: Record) -> None:
    """Validate generated fields against the RootTrace cloudrca_records models."""
    if any(isinstance(value, bool) for value in record.values()):
        raise ValueError("boolean values are not valid in CloudRCA records")
    record_type = record.get("cloudrca_record")
    if not isinstance(record_type, str) or record_type not in {
        "app.request_summary",
        "app.error",
        "app.pool_snapshot",
        "host.heartbeat",
    }:
        raise ValueError(f"unsupported collector record type: {record_type!r}")

    for field in ("source", "event_id", "instance_id"):
        _validate_text(record, field)
    timestamp = record.get("timestamp")
    if not isinstance(timestamp, str) or not timestamp:
        raise ValueError("timestamp must be a non-empty string")
    parse_utc_timestamp(timestamp)
    if record.get("level") is not None and not isinstance(record.get("level"), str):
        raise ValueError("level must be a string when provided")

    if record_type == "app.request_summary":
        _validate_text(record, "service")
        _validate_count(record.get("window_seconds"), "window_seconds", minimum=1)
        request_count = _validate_count(record.get("request_count"), "request_count")
        for field in ("error_5xx_count", "write_count"):
            value = record.get(field)
            if value is not None:
                value = _validate_count(value, field)
                if value > request_count:
                    raise ValueError(f"{field} cannot exceed request_count")
        for field in _SUMMARY_MEASURES:
            value = record.get(field)
            if value is not None:
                _validate_measure(value, field)
        if record.get("route") is not None:
            _validate_text(record, "route")
    elif record_type == "app.error":
        _validate_text(record, "service")
        reported_by = _validate_text(record, "reported_by")
        if reported_by not in {"application", "database"}:
            raise ValueError("reported_by must be application or database")
        _validate_text(record, "error_class")
        _validate_text(record, "message", maximum=2000)
        if reported_by == "database":
            _validate_text(record, "database_id")
        for field in ("request_id", "route", "method", "operation", "database_id"):
            if record.get(field) is not None:
                _validate_text(record, field)
        status = record.get("status")
        if status is not None:
            status = _validate_count(status, "status", minimum=100)
            if status > 599:
                raise ValueError("status must not exceed 599")
        for field in ("duration_ms", "db_wait_ms"):
            value = record.get(field)
            if value is not None:
                _validate_measure(value, field)
    elif record_type == "app.pool_snapshot":
        _validate_text(record, "service")
        pool_values: dict[str, int] = {}
        for field in _POOL_MEASURES:
            value = record.get(field)
            if value is not None:
                pool_values[field] = _validate_count(value, field)
        if not any(record.get(field) is not None for field in _POOL_MEASURES):
            raise ValueError("app.pool_snapshot requires at least one pool measurement")
        pool_size = pool_values.get("db_pool_size")
        checked_out = pool_values.get("db_pool_checked_out")
        overflow = pool_values.get("db_pool_overflow")
        if (
            pool_size is not None
            and checked_out is not None
            and overflow is not None
            and checked_out > pool_size + overflow
        ):
            raise ValueError("db_pool_checked_out cannot exceed db_pool_size + db_pool_overflow")
    else:
        heartbeat_fields = (
            "load_1m",
            "load_5m",
            "cpu_count",
            "mem_available_mb",
            "mem_total_mb",
            "disk_free_mb",
            "disk_total_mb",
        )
        has_measurement = False
        for field in heartbeat_fields:
            value = record.get(field)
            if value is None:
                continue
            has_measurement = True
            if field == "cpu_count":
                _validate_count(value, field, minimum=1)
            else:
                _validate_measure(value, field)
        if not has_measurement:
            raise ValueError("host.heartbeat requires at least one actual measurement")
        for field in ("db_pool_size", "db_pool_checked_out", "db_pool_overflow"):
            if record.get(field) is not None:
                raise ValueError("SQLite lock contention is not a SQLAlchemy pool measurement")


def _stable_event_id(identity: Record) -> str:
    encoded = json.dumps(
        identity,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return f"lab-{hashlib.sha256(encoded.encode('utf-8')).hexdigest()[:40]}"


def _record_base(
    record_type: str,
    timestamp: datetime,
    scenario: str,
    instance_id: str,
    log_stream: str,
    *,
    level: str | None = None,
) -> Record:
    record: Record = {
        "cloudrca_record": record_type,
        "timestamp": _format_timestamp(timestamp),
        "source": f"synthetic-lab:{scenario}",
        "instance_id": instance_id,
        "log_group": f"microservices-lab/{scenario}",
        "log_stream": log_stream,
        "scenario": scenario,
    }
    if level is not None:
        record["level"] = level
    return record


def _instance_id() -> str:
    hostname = platform.node().strip()
    if not hostname:
        raise ValueError("the current host did not provide a usable hostname")
    return f"local:{hostname}"


def _build_summary(
    entries: list[LogEntry],
    scenario: str,
    instance_id: str,
    bucket_start: datetime,
    bucket_seconds: int,
) -> Record:
    service = entries[0].service
    record = _record_base(
        "app.request_summary",
        bucket_start,
        scenario,
        instance_id,
        service,
    )
    record.update(
        {
            "service": service,
            "window_seconds": bucket_seconds,
            "request_count": len(entries),
            "source_files": sorted({entry.path.name for entry in entries}),
        }
    )
    observed_sources = sorted(
        {entry.observed_source for entry in entries if entry.observed_source is not None}
    )
    if observed_sources:
        record["observed_sources"] = observed_sources

    if all(entry.status_code is not None for entry in entries):
        record["error_5xx_count"] = sum(
            1 for entry in entries if entry.status_code is not None and entry.status_code >= 500
        )
    if all(entry.method is not None for entry in entries):
        record["write_count"] = sum(
            1 for entry in entries if entry.method is not None and entry.method.upper() in _WRITE_METHODS
        )
    routes = {entry.route for entry in entries}
    if len(routes) == 1:
        route = next(iter(routes))
        if route is not None:
            record["route"] = route
    durations = [entry.duration_ms for entry in entries]
    if all(duration is not None for duration in durations):
        measured_durations = sorted(duration for duration in durations if duration is not None)
        p95_index = math.ceil(0.95 * len(measured_durations)) - 1
        record["p95_duration_ms"] = measured_durations[p95_index]
        record["max_duration_ms"] = measured_durations[-1]

    record["event_id"] = _stable_event_id(
        {
            "record": "app.request_summary",
            "scenario": scenario,
            "service": service,
            "bucket_start": _format_timestamp(bucket_start),
            "window_seconds": bucket_seconds,
        }
    )
    validate_record(record)
    return record


def _exception_class(value: object) -> str:
    if isinstance(value, str) and value:
        last_line = next((line.strip() for line in reversed(value.splitlines()) if line.strip()), "")
        candidate = last_line.split(":", maxsplit=1)[0].strip()
        if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", candidate):
            return candidate[:256]
    return "ApplicationLogError"


def _make_error_record(
    entry: LogEntry,
    scenario: str,
    instance_id: str,
    correlated_request: LogEntry | None,
    *,
    generated_from_status: bool = False,
) -> Record:
    exception = entry.raw.get("exception")
    if generated_from_status:
        status = entry.status_code
        message = f"Observed HTTP {status} response for {entry.method} {entry.route}"
        error_class = "HTTPStatusError"
        level = "WARNING" if status is not None and status < 500 else "ERROR"
    else:
        message = entry.event
        if isinstance(exception, str) and exception:
            last_line = next((line.strip() for line in reversed(exception.splitlines()) if line.strip()), "")
            message = f"{entry.event}: {last_line or exception}"
        error_class = _exception_class(exception)
        level = entry.level

    record = _record_base(
        "app.error",
        entry.timestamp,
        scenario,
        instance_id,
        entry.service,
        level=level,
    )
    record.update(
        {
            "reported_by": "application",
            "service": entry.service,
            "error_class": error_class,
            "message": message[:2000],
            "source_file": entry.path.name,
            "source_line": entry.line_number,
        }
    )
    if isinstance(exception, str) and exception:
        record["observed_exception"] = exception
    if entry.observed_source is not None:
        record["observed_source"] = entry.observed_source
    observed_fields = {
        key: value
        for key, value in entry.raw.items()
        if key not in _COMMON_LOG_FIELDS
    }
    if observed_fields:
        record["observed_fields"] = observed_fields
    request_id = entry.request_id or (
        correlated_request.request_id if correlated_request is not None else None
    )
    method = entry.method or (correlated_request.method if correlated_request else None)
    route = entry.route or (correlated_request.route if correlated_request else None)
    status = entry.status_code or (
        correlated_request.status_code if correlated_request is not None else None
    )
    duration = entry.duration_ms
    if duration is None and correlated_request is not None:
        duration = correlated_request.duration_ms
    if request_id is not None:
        record["request_id"] = request_id
    if method is not None:
        record["method"] = method
    if route is not None:
        record["route"] = route
    if status is not None:
        record["status"] = status
    if duration is not None:
        record["duration_ms"] = duration

    identity: Record = {
        "record": "app.error",
        "scenario": scenario,
        "source_path": entry.path.as_posix(),
        "source_line": entry.line_number,
        "raw": entry.raw,
        "generated_from_status": "true" if generated_from_status else "false",
    }
    record["event_id"] = _stable_event_id(identity)
    validate_record(record)
    return record


def _make_pool_snapshot_record(
    entry: LogEntry,
    scenario: str,
    instance_id: str,
) -> Record:
    record = _record_base(
        "app.pool_snapshot",
        entry.timestamp,
        scenario,
        instance_id,
        entry.service,
        level=entry.level,
    )
    record["service"] = entry.service
    for field in _POOL_MEASURES:
        value = _optional_pool_count(entry.raw, field)
        if value is not None:
            record[field] = value
    record["event_id"] = _stable_event_id(
        {
            "record": "app.pool_snapshot",
            "scenario": scenario,
            "source_path": entry.path.as_posix(),
            "source_line": entry.line_number,
            "raw": entry.raw,
        }
    )
    validate_record(record)
    return record


def _host_measurements() -> tuple[dict[str, int | float], list[str]]:
    measures: dict[str, int | float] = {}
    notes: list[str] = []
    cpu_count = os.cpu_count()
    if cpu_count is not None and cpu_count > 0:
        measures["cpu_count"] = cpu_count
    else:
        notes.append("CPU count unavailable")

    try:
        disk = shutil.disk_usage(Path(__file__).resolve().parents[1])
    except OSError as error:
        notes.append(f"disk usage unavailable: {error}")
    else:
        if disk.total > 0:
            measures["disk_free_mb"] = disk.free / (1024 * 1024)
            measures["disk_total_mb"] = disk.total / (1024 * 1024)
        else:
            notes.append("disk usage returned no total capacity")

    if hasattr(os, "getloadavg"):
        try:
            load_1m, load_5m, _ = os.getloadavg()
        except OSError as error:
            notes.append(f"load averages unavailable: {error}")
        else:
            measures["load_1m"] = load_1m
            measures["load_5m"] = load_5m
    else:
        notes.append("load averages are not supported on this platform")
    return measures, notes


def _make_host_record(
    scenario: str,
    timestamp: datetime,
    instance_id: str,
    measures: dict[str, int | float],
) -> Record | None:
    if not measures:
        return None
    record = _record_base(
        "host.heartbeat",
        timestamp,
        scenario,
        instance_id,
        "host",
    )
    record.update(measures)
    record["event_id"] = _stable_event_id(
        {
            "record": "host.heartbeat",
            "scenario": scenario,
            "timestamp": _format_timestamp(timestamp),
            "instance_id": instance_id,
            "measures": measures,
        }
    )
    validate_record(record)
    return record


def collect_records(
    log_paths: Sequence[Path],
    *,
    scenario: str,
    start: datetime,
    end: datetime,
    window_seconds: int = 60,
    include_host_snapshot: bool = False,
    now: datetime | None = None,
) -> CollectionResult:
    if not _SCENARIO_PATTERN.fullmatch(scenario):
        raise ValueError("scenario must be a 1-64 character alphanumeric/dot/underscore/hyphen slug")
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError("time-window boundaries must include a UTC offset")
    start = start.astimezone(UTC)
    end = end.astimezone(UTC)
    if start.microsecond or end.microsecond:
        raise ValueError("time-window boundaries must have whole-second precision")
    if end <= start:
        raise ValueError("window end must be later than window start")
    if (
        isinstance(window_seconds, bool)
        or not isinstance(window_seconds, int)
        or window_seconds <= 0
    ):
        raise ValueError("window_seconds must be a positive integer")
    entries = _read_logs(log_paths)
    instance_id = _instance_id()

    in_window: list[LogEntry] = []
    ignored_outside_window = 0
    for entry in entries:
        if start <= entry.timestamp < end:
            in_window.append(entry)
        else:
            ignored_outside_window += 1

    request_entries = [entry for entry in in_window if entry.event in _REQUEST_EVENTS]
    pool_snapshot_entries = [
        entry for entry in in_window if entry.event == _POOL_SNAPSHOT_EVENT
    ]
    error_entries = [
        entry
        for entry in in_window
        if entry.event == "http_request_failed"
        or (entry.level.upper() in _ERROR_LEVELS and entry.event != "http_request_completed")
    ]
    request_index: dict[tuple[str, str], list[LogEntry]] = defaultdict(list)
    groups: dict[tuple[str, datetime], list[LogEntry]] = defaultdict(list)
    for entry in request_entries:
        if entry.request_id is not None:
            request_index[(entry.service, entry.request_id)].append(entry)
        elapsed_seconds = int((entry.timestamp - start).total_seconds())
        bucket_offset = elapsed_seconds // window_seconds * window_seconds
        bucket_start = start + timedelta(seconds=bucket_offset)
        groups[(entry.service, bucket_start)].append(entry)

    def correlated_request(entry: LogEntry) -> LogEntry | None:
        if entry.request_id is None:
            return None
        candidates = request_index.get((entry.service, entry.request_id), [])
        if not candidates:
            return None
        return min(candidates, key=lambda candidate: abs((candidate.timestamp - entry.timestamp).total_seconds()))

    records: list[Record] = []
    explicit_error_request_keys: set[tuple[Path, int]] = set()
    for entry in error_entries:
        matched_request = correlated_request(entry)
        if matched_request is not None:
            explicit_error_request_keys.add((matched_request.path, matched_request.line_number))

    for (_, bucket_start), entries_in_group in groups.items():
        bucket_length = min(window_seconds, int((end - bucket_start).total_seconds()))
        records.append(
            _build_summary(entries_in_group, scenario, instance_id, bucket_start, bucket_length)
        )

    for entry in error_entries:
        records.append(
            _make_error_record(entry, scenario, instance_id, correlated_request(entry))
        )
    for entry in pool_snapshot_entries:
        records.append(_make_pool_snapshot_record(entry, scenario, instance_id))
    for entry in request_entries:
        if entry.status_code is None or entry.status_code < 500:
            continue
        if (entry.path, entry.line_number) in explicit_error_request_keys:
            continue
        records.append(
            _make_error_record(
                entry,
                scenario,
                instance_id,
                correlated_request(entry),
                generated_from_status=True,
            )
        )

    host_snapshot_note: str | None = None
    if include_host_snapshot:
        snapshot_time = (now or datetime.now(UTC)).astimezone(UTC)
        if start <= snapshot_time < end:
            measurements, measurement_notes = _host_measurements()
            snapshot = _make_host_record(
                scenario,
                snapshot_time,
                instance_id,
                measurements,
            )
            if snapshot is None:
                host_snapshot_note = (
                    "host snapshot omitted: no supported host measurements were available"
                )
            else:
                records.append(snapshot)
            if measurement_notes:
                details = "; ".join(measurement_notes)
                if host_snapshot_note is None:
                    host_snapshot_note = f"host snapshot included; unavailable measurements: {details}"
                else:
                    host_snapshot_note = f"{host_snapshot_note}; {details}"
        else:
            host_snapshot_note = "host snapshot omitted: collection time is outside the selected window"

    records.sort(
        key=lambda record: (
            str(record["timestamp"]),
            str(record["cloudrca_record"]),
            str(record.get("service", record.get("instance_id", ""))),
            str(record["event_id"]),
        )
    )
    for record in records:
        validate_record(record)

    counts = {
        record_type: sum(1 for record in records if record["cloudrca_record"] == record_type)
        for record_type in (
            "app.request_summary",
            "app.error",
            "app.pool_snapshot",
            "host.heartbeat",
        )
    }
    ignored_non_request_events = sum(
        1
        for entry in in_window
        if entry.event not in _REQUEST_EVENTS
        and entry.event != _POOL_SNAPSHOT_EVENT
        and entry.level.upper() not in _ERROR_LEVELS
    )
    return CollectionResult(
        records=records,
        counts=counts,
        ignored_non_request_events=ignored_non_request_events,
        ignored_outside_window=ignored_outside_window,
        host_snapshot_note=host_snapshot_note,
    )


def write_jsonl_atomic(output_path: Path, records: Sequence[Record], input_paths: Sequence[Path]) -> Path:
    output = output_path.expanduser().resolve(strict=False)
    if output.suffix.lower() != ".jsonl":
        raise ValueError("output path must have a .jsonl extension")
    resolved_inputs = {path.expanduser().resolve(strict=False) for path in input_paths}
    if output in resolved_inputs:
        raise ValueError("output path must not overwrite an input log file")
    output.parent.mkdir(parents=True, exist_ok=True)

    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output.name}.",
        suffix=".tmp",
        dir=output.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8", newline="\n") as output_file:
            for record in records:
                output_file.write(
                    json.dumps(
                        record,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=True,
                        allow_nan=False,
                    )
                )
                output_file.write("\n")
            output_file.flush()
            os.fsync(output_file.fileno())
        os.replace(temporary_path, output)
    except BaseException:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass
        raise
    return output


def _positive_integer(value: str) -> int:
    try:
        number = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("value must be a positive integer") from error
    if number <= 0:
        raise argparse.ArgumentTypeError("value must be a positive integer")
    return number


def _scenario(value: str) -> str:
    if not _SCENARIO_PATTERN.fullmatch(value):
        raise argparse.ArgumentTypeError(
            "scenario must be a 1-64 character alphanumeric/dot/underscore/hyphen slug"
        )
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Convert lab JSON service logs into RootTrace-compatible JSONL evidence."
    )
    parser.add_argument("--logs", type=Path, nargs="+", required=True, help="structured service log files")
    parser.add_argument("--scenario", type=_scenario, required=True, help="scenario label stored in source metadata")
    parser.add_argument("--start", required=True, help="inclusive ISO-8601 time-window start with UTC offset")
    parser.add_argument("--end", required=True, help="exclusive ISO-8601 time-window end with UTC offset")
    parser.add_argument("--window-seconds", type=_positive_integer, default=60)
    parser.add_argument("--output", type=Path, required=True, help="destination .jsonl file")
    parser.add_argument(
        "--include-host-snapshot",
        action="store_true",
        help="include actual local host measurements if collection time is inside the window",
    )
    return parser


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    try:
        start = parse_utc_timestamp(args.start)
        end = parse_utc_timestamp(args.end)
        result = collect_records(
            args.logs,
            scenario=args.scenario,
            start=start,
            end=end,
            window_seconds=args.window_seconds,
            include_host_snapshot=args.include_host_snapshot,
        )
        output = write_jsonl_atomic(args.output, result.records, args.logs)
    except (CollectionInputError, OSError, ValueError) as error:
        print(f"Collection failed: {error}", file=sys.stderr)
        return 2

    total = sum(result.counts.values())
    print(f"Wrote {total} records to {output}:")
    for record_type, count in result.counts.items():
        print(f"  {record_type}: {count}")
    if result.ignored_non_request_events:
        print(f"Ignored valid non-request/non-error log events: {result.ignored_non_request_events}")
    if result.ignored_outside_window:
        print(f"Ignored log entries outside the selected window: {result.ignored_outside_window}")
    if result.host_snapshot_note:
        print(result.host_snapshot_note)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
