"""Fail-closed rollback and recovery checks for the local microservices shop."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import Column, Engine, MetaData, String, Table, insert, select, update
from sqlalchemy.exc import IntegrityError

metadata = MetaData()
executions = Table(
    "rollback_executions",
    metadata,
    Column("incident_id", String, primary_key=True),
    Column("owner_id", String, nullable=False),
    Column("status", String, nullable=False),
    Column("created_at", String, nullable=False),
    Column("updated_at", String, nullable=False),
    Column("target_version", String),
    Column("details", String, nullable=False),
)

ROLLBACK_COMMAND = ("python", "scripts/deploy.py", "rollback")
TELEMETRY_WINDOW = timedelta(minutes=2)
DEPLOYMENT_MAX_AGE = timedelta(minutes=30)
MIN_SAMPLES = 3
MAX_PRE_ERROR_RATE = 0.5
MAX_POST_ERROR_RATE = 0.1
MIN_ERROR_RATE_DROP = 0.3


@dataclass(frozen=True)
class Rate:
    start: str
    end: str
    failed_requests: int | None
    total_requests: int | None
    error_rate: float | None
    reason: str | None = None


def utc(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(UTC) if parsed.tzinfo is not None else None


def read_json_lines(path: Path) -> list[dict[str, Any]] | None:
    try:
        if not path.is_file():
            return None
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    result: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            return None
        if not isinstance(item, dict):
            return None
        result.append(item)
    return result


def error_rate(path: Path, start: datetime, end: datetime) -> Rate:
    records = read_json_lines(path)
    if records is None:
        return Rate(start.isoformat(), end.isoformat(), None, None, None, "telemetry is missing or unreadable")
    requests: list[int] = []
    for record in records:
        at = utc(record.get("timestamp"))
        if (
            at is not None
            and start <= at <= end
            and record.get("event") == "http_request_completed"
            and record.get("method") == "POST"
            and record.get("path") == "/orders"
            and isinstance(record.get("status_code"), int)
        ):
            requests.append(int(record["status_code"]))
    if not requests:
        return Rate(start.isoformat(), end.isoformat(), None, 0, None, "no requests in telemetry window")
    if len(requests) < MIN_SAMPLES:
        return Rate(start.isoformat(), end.isoformat(), sum(code >= 500 for code in requests), len(requests), None, "insufficient telemetry samples")
    failed = sum(code >= 500 for code in requests)
    return Rate(start.isoformat(), end.isoformat(), failed, len(requests), failed / len(requests))


def services_for_incident(events: list[dict[str, Any]]) -> tuple[str | None, int]:
    counts: dict[str, int] = {}
    for item in events:
        service, event = item.get("service"), item.get("event", item.get("cloudrca_record"))
        if service not in {"gateway", "orders", "inventory"}:
            continue
        status = item.get("status_code", item.get("status"))
        if event == "http_request_completed" and isinstance(status, int) and status >= 500:
            counts[str(service)] = counts.get(str(service), 0) + 1
        elif event == "app.error" and isinstance(status, int) and status >= 500:
            counts[str(service)] = counts.get(str(service), 0) + 1
        elif event == "app.request_summary" and isinstance(item.get("error_5xx_count"), int):
            counts[str(service)] = max(counts.get(str(service), 0), int(item["error_5xx_count"]))
    return (next(iter(counts)), counts[next(iter(counts))]) if len(counts) == 1 else (None, sum(counts.values()))


def deployment_records(shop_dir: Path) -> list[dict[str, Any]] | None:
    rows = read_json_lines(shop_dir / ".deploy" / "changes.jsonl")
    if rows is None:
        return None
    required = {"version", "commit", "deployed_at", "action", "healthy", "services_changed"}
    if any(not required.issubset(row) or not isinstance(row.get("services_changed"), list) for row in rows):
        return None
    return rows


def matching_deployment(
    records: list[dict[str, Any]], service: str, incident_at: datetime, now: datetime
) -> tuple[dict[str, Any] | None, str | None]:
    candidates = [
        record for record in records
        if record.get("action") == "deploy"
        and record.get("service") == "microservices-lab"
        and (at := utc(record.get("deployed_at"))) is not None
        and at <= incident_at
        and now - at <= DEPLOYMENT_MAX_AGE
    ]
    candidates.sort(key=lambda item: utc(item["deployed_at"]) or datetime.min.replace(tzinfo=UTC), reverse=True)
    if not candidates:
        return None, "no recent deployment matches the affected service"
    current = candidates[0]
    if service not in current.get("services_changed", []):
        return None, "the latest recent deployment does not belong to the affected service"
    current_at = utc(current.get("deployed_at"))
    if current_at is None:
        return None, "the matching deployment timestamp is invalid"
    later = [
        row for row in records
        if row.get("action") in {"deploy", "rollback"}
        and service in row.get("services_changed", [])
        and (at := utc(row.get("deployed_at"))) is not None
        and current_at < at <= now
    ]
    if later:
        return None, "the matching deployment is no longer the latest change for this service"
    return current, None


def previous_healthy(records: list[dict[str, Any]], service: str) -> dict[str, Any] | None:
    """Mirror deploy.py's version replay and return the exact candidate its rollback command will choose."""
    versions: list[dict[str, Any]] = []
    for record in records:
        if record.get("action") == "rollback":
            restored = record.get("restored_version")
            indexes = [index for index, item in enumerate(versions) if item.get("version") == restored]
            if not indexes:
                return None
            index = indexes[-1]
            del versions[index + 1 :]
            versions[index] = {**versions[index], "healthy": record.get("healthy") is True}
        else:
            versions.append(record)
    for candidate in reversed(versions[:-1]):
        if candidate.get("healthy") is True and candidate.get("commit") != versions[-1].get("commit"):
            if service in candidate.get("services_changed", []):
                return candidate
            return None
    return None


def _request(url: str, *, body: bytes | None = None, timeout: float = 5.0) -> tuple[int, dict[str, Any], dict[str, str]]:
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST" if body is not None else "GET")
    with urllib.request.urlopen(request, timeout=timeout) as response:
        payload = json.loads(response.read())
        return response.status, payload if isinstance(payload, dict) else {}, dict(response.headers.items())


class RollbackController:
    def __init__(self, engine: Engine, shop_dir: Path, port_offset: int = 0) -> None:
        if not 0 <= port_offset <= 57000:
            raise ValueError("shop port offset must be between 0 and 57000")
        self.engine, self.shop_dir = engine, shop_dir
        self.port_offset = port_offset
        metadata.create_all(engine)

    def _claim(self, incident_id: str, owner_id: str, status: str, details: dict[str, object]) -> bool:
        now = datetime.now(UTC).isoformat()
        try:
            with self.engine.begin() as connection:
                connection.execute(insert(executions).values(
                    incident_id=incident_id, owner_id=owner_id, status=status, created_at=now,
                    updated_at=now, target_version=None, details=json.dumps(details),
                ))
        except IntegrityError:
            return False
        return True

    def _update(self, incident_id: str, status: str, target: str | None, details: dict[str, object]) -> dict[str, object]:
        now = datetime.now(UTC).isoformat()
        serialized = json.dumps(details)
        with self.engine.begin() as connection:
            connection.execute(update(executions).where(executions.c.incident_id == incident_id).values(
                status=status, updated_at=now, target_version=target, details=serialized,
            ))
        return {"incident_id": incident_id, "status": status, "target_version": target, **details}

    def get(self, incident_id: str) -> dict[str, object] | None:
        with self.engine.connect() as connection:
            row = connection.execute(select(executions).where(executions.c.incident_id == incident_id)).first()
        if row is None:
            return None
        details = json.loads(str(row.details))
        return {"incident_id": incident_id, "status": str(row.status), "target_version": row.target_version, **details}

    def execute(self, incident_id: str, owner_id: str, incident: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, object]:
        now = datetime.now(UTC)
        incident_at = utc(incident.get("timestamp"))
        service, failure_count = services_for_incident(events)
        detail: dict[str, object] = {"safety_reasons": [], "service": service, "command": list(ROLLBACK_COMMAND)}
        reasons: list[str] = []
        records = deployment_records(self.shop_dir)
        deployment: dict[str, Any] | None = None
        target: dict[str, Any] | None = None
        pre = error_rate(self.shop_dir / ".deploy" / "app" / "logs" / f"{service}.jsonl", now - TELEMETRY_WINDOW, now) if service else None
        if failure_count < MIN_SAMPLES:
            reasons.append("incident evidence has fewer than three matching failed requests")
        if service is None:
            reasons.append("incident evidence does not identify one affected shop service")
        if incident_at is None:
            reasons.append("incident timestamp is missing or invalid")
        if records is None:
            reasons.append("deployment history is missing or invalid")
        elif service and incident_at:
            deployment, problem = matching_deployment(records, service, incident_at, now)
            if problem:
                reasons.append(problem)
            target = previous_healthy(records, service)
            if target is None:
                reasons.append("no previous healthy deployment is available for the affected service")
        if pre is None:
            reasons.append("affected service is unknown")
        elif pre.error_rate is None:
            reasons.append(pre.reason or "before telemetry is unavailable")
        elif pre.error_rate < MAX_PRE_ERROR_RATE:
            reasons.append("before error rate is below the deployment-failure threshold")
        if ROLLBACK_COMMAND != ("python", "scripts/deploy.py", "rollback"):
            reasons.append("rollback action is not allowlisted")
        detail.update({
            "safety_reasons": reasons,
            "deployment_version": deployment.get("version") if deployment else None,
            "target_version": target.get("version") if target else None,
            "before_error_rate": asdict(pre) if pre else None,
        })
        if not self._claim(incident_id, owner_id, "unsafe" if reasons else "in_progress", detail):
            existing = self.get(incident_id)
            return {**(existing or {}), "duplicate": True}
        if reasons:
            return self._update(incident_id, "unsafe", None, detail)

        assert service is not None and target is not None and pre is not None
        env = {
            **os.environ,
            "ROOTTRACE_EXPECT_ROLLBACK_VERSION": str(target["version"]),
            "ROOTTRACE_SHOP_PORT_OFFSET": str(self.port_offset),
        }
        command = [sys.executable, "scripts/deploy.py", "rollback"]
        try:
            result = subprocess.run(command, cwd=self.shop_dir, env=env, capture_output=True, text=True, timeout=180, check=False)
            output = json.loads(result.stdout) if result.stdout.strip() else {}
            if not isinstance(output, dict):
                output = {}
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as error:
            detail["failure"] = f"rollback command failed: {type(error).__name__}"
            return self._update(incident_id, "rollback_failed", str(target["version"]), detail)
        detail["execution"] = {"returncode": result.returncode, "stdout": result.stdout[-4000:], "stderr": result.stderr[-4000:]}
        if result.returncode != 0 or output.get("healthy") is not True or output.get("restored_version") != target.get("version"):
            detail["failure"] = "rollback command failed or did not restore the verified target"
            return self._update(incident_id, "rollback_failed", str(target["version"]), detail)

        health: list[bool] = []
        post_start = datetime.now(UTC)
        ready_urls = tuple(
            f"http://127.0.0.1:{port + self.port_offset}/readyz" for port in (8080, 8001, 8002)
        )
        for url in ready_urls:
            try:
                status, payload, headers = _request(url)
                has_instance = any(name.lower() == "x-shop-instance" and value for name, value in headers.items())
                health.append(status == 200 and payload.get("status") == "ready" and has_instance)
            except (OSError, ValueError, urllib.error.URLError):
                health.append(False)
        verified_history = deployment_records(self.shop_dir)
        latest = verified_history[-1] if verified_history else None
        detail["previous_healthy_version_running"] = (
            all(health)
            and output.get("restored_version") == target.get("version")
            and latest is not None
            and latest.get("action") == "rollback"
            and latest.get("restored_version") == target.get("version")
            and latest.get("healthy") is True
        )
        order_results: list[dict[str, object]] = []
        db_path = self.shop_dir / ".deploy" / "app" / "data" / "shop.sqlite3"
        for index in range(MIN_SAMPLES):
            try:
                status, response, _ = _request(
                    f"http://127.0.0.1:{8080 + self.port_offset}/orders",
                    body=json.dumps({"sku": "widget-1", "quantity": 1}).encode(), timeout=8.0,
                )
                order_id = response.get("order_id")
                persisted = False
                if status == 201 and isinstance(order_id, str) and db_path.is_file():
                    with sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True, timeout=2) as connection:
                        persisted = connection.execute("SELECT 1 FROM orders WHERE order_id = ?", (order_id,)).fetchone() is not None
                order_results.append({"order_id": order_id, "http_status": status, "persisted": persisted})
            except (OSError, ValueError, sqlite3.Error, urllib.error.URLError) as error:
                order_results.append({"http_status": None, "persisted": False, "failure": type(error).__name__})
        detail["test_orders"] = order_results
        time_end = datetime.now(UTC)
        post = error_rate(self.shop_dir / ".deploy" / "app" / "logs" / "gateway.jsonl", post_start, time_end)
        detail["after_error_rate"] = asdict(post)
        rates_ok = (
            pre.error_rate is not None and post.error_rate is not None
            and post.error_rate <= MAX_POST_ERROR_RATE
            and pre.error_rate - post.error_rate >= MIN_ERROR_RATE_DROP
        )
        orders_ok = len(order_results) == MIN_SAMPLES and all(item.get("persisted") is True for item in order_results)
        recovered = detail["previous_healthy_version_running"] is True and orders_ok and rates_ok
        detail["recovery_thresholds"] = {
            "minimum_samples": MIN_SAMPLES, "maximum_post_error_rate": MAX_POST_ERROR_RATE,
            "minimum_rate_drop": MIN_ERROR_RATE_DROP, "satisfied": rates_ok,
        }
        detail["recovery_decision"] = "recovered" if recovered else "not_recovered" if post.error_rate is not None else "recovery_unverified"
        return self._update(incident_id, "recovered" if recovered else "not_recovered" if post.error_rate is not None else "recovery_unverified", str(target["version"]), detail)
