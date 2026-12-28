"""Safety, atomic attempt, deployment, and recovery checks for shop rollback."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from cloudrca_backend import rollback
from sqlalchemy import create_engine


def at(delta: timedelta = timedelta()) -> str:
    return (datetime.now(UTC) + delta).isoformat().replace("+00:00", "Z")


def deploy_record(version: str, commit: str, delta: timedelta, *, healthy: bool = True) -> dict[str, Any]:
    return {
        "service": "microservices-lab", "version": version, "commit": commit,
        "deployed_at": at(delta), "action": "deploy", "healthy": healthy,
        "services_changed": ["gateway", "orders", "inventory"],
    }


def setup_shop(path: Path, *, deployment_history: list[dict[str, Any]] | None = None, telemetry: list[dict[str, Any]] | None = None) -> Path:
    state = path / ".deploy"
    (state / "app" / "logs").mkdir(parents=True)
    records = deployment_history if deployment_history is not None else [
        deploy_record("v1", "a", timedelta(minutes=-10)),
        deploy_record("v2", "b", timedelta(minutes=-5)),
        deploy_record("v3", "c", timedelta(minutes=-2)),
    ]
    (state / "changes.jsonl").write_text("".join(json.dumps(row) + "\n" for row in records), encoding="utf-8")
    log_rows = telemetry if telemetry is not None else [
        {"timestamp": at(timedelta(seconds=-25 + index)), "event": "http_request_completed", "service": "gateway", "method": "POST", "path": "/orders", "status_code": 503 if index < 2 else 201}
        for index in range(3)
    ]
    (state / "app" / "logs" / "gateway.jsonl").write_text("".join(json.dumps(row) + "\n" for row in log_rows), encoding="utf-8")
    db_path = state / "app" / "data" / "shop.sqlite3"
    db_path.parent.mkdir()
    with sqlite3.connect(db_path) as connection:
        connection.execute("CREATE TABLE orders (order_id TEXT PRIMARY KEY)")
        connection.executemany("INSERT INTO orders VALUES (?)", [(f"order-{index}",) for index in range(3)])
    return path


def evidence(service: str = "gateway", status: int = 503) -> list[dict[str, Any]]:
    return [
        {"event": "http_request_completed", "service": service, "method": "POST", "path": "/orders", "status_code": status}
        for _ in range(3)
    ]


def incident() -> dict[str, Any]:
    return {"timestamp": at(timedelta(minutes=-1)), "event_ids": ["e1", "e2", "e3"]}


def append_success_logs(shop: Path) -> None:
    path = shop / ".deploy" / "app" / "logs" / "gateway.jsonl"
    with path.open("a", encoding="utf-8") as output:
        for index in range(3):
            output.write(json.dumps({
                "timestamp": at(timedelta(milliseconds=index)), "event": "http_request_completed",
                "service": "gateway", "method": "POST", "path": "/orders", "status_code": 201,
            }) + "\n")


def test_matching_deployment_requires_recent_service_match() -> None:
    rows = [deploy_record("v1", "a", timedelta(minutes=-40)), deploy_record("v2", "b", timedelta(minutes=-2))]
    deployment, problem = rollback.matching_deployment(rows, "gateway", datetime.now(UTC), datetime.now(UTC))
    assert deployment is not None and deployment["version"] == "v2" and problem is None
    _, problem = rollback.matching_deployment(rows, "inventory", datetime.now(UTC), datetime.now(UTC))
    assert problem is None
    _, problem = rollback.matching_deployment([deploy_record("v1", "a", timedelta(minutes=-40))], "gateway", datetime.now(UTC), datetime.now(UTC))
    assert problem == "no recent deployment matches the affected service"
    wrong = [deploy_record("v1", "a", timedelta(minutes=-10)), deploy_record("v2", "b", timedelta(minutes=-2))]
    wrong[-1]["services_changed"] = ["orders"]
    _, problem = rollback.matching_deployment(wrong, "gateway", datetime.now(UTC), datetime.now(UTC))
    assert problem == "the latest recent deployment does not belong to the affected service"


@pytest.mark.parametrize("events,service", [(evidence("orders"), "orders"), (evidence("gateway"), "gateway")])
def test_deployment_evidence_requires_one_service(events: list[dict[str, Any]], service: str) -> None:
    assert rollback.services_for_incident(events) == (service, 3)
    assert rollback.services_for_incident(events[:2])[1] == 2
    assert rollback.services_for_incident(evidence("gateway") + evidence("orders"))[0] is None
    summary = [{"cloudrca_record": "app.request_summary", "service": "gateway", "error_5xx_count": 4}]
    assert rollback.services_for_incident(summary) == ("gateway", 4)


def test_successful_real_command_result_and_recovery_verification(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shop = setup_shop(tmp_path / "shop")
    calls: list[list[str]] = []
    order_count = 0

    def run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append(command)
        assert command[1:] == ["scripts/deploy.py", "rollback"]
        assert kwargs["cwd"] == shop
        assert kwargs["env"]["ROOTTRACE_SHOP_PORT_OFFSET"] == "100"
        history_path = shop / ".deploy" / "changes.jsonl"
        with history_path.open("a", encoding="utf-8") as history:
            history.write(json.dumps({
                **deploy_record("v4", "b", timedelta()), "action": "rollback",
                "restored_version": "v2", "rolled_back_version": "v3",
            }) + "\n")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"healthy": True, "restored_version": "v2"}), stderr="")

    def request(url: str, *, body: bytes | None = None, timeout: float = 5.0) -> tuple[int, dict[str, Any], dict[str, str]]:
        nonlocal order_count
        del timeout
        if body is None:
            assert url.endswith(("8180/readyz", "8101/readyz", "8102/readyz"))
            return 200, {"status": "ready"}, {"X-Shop-Instance": "unit-test"}
        assert url.endswith("8180/orders")
        append_success_logs(shop)
        order_id = f"order-{order_count}"
        order_count += 1
        # setup_shop persisted these three exact test IDs in its order database.
        return 201, {"order_id": order_id}, {}

    monkeypatch.setattr(rollback.subprocess, "run", run)
    monkeypatch.setattr(rollback, "_request", request)
    engine = create_engine(f"sqlite:///{tmp_path / 'roottrace.sqlite'}")
    controller = rollback.RollbackController(engine, shop, port_offset=100)
    result = controller.execute("incident-1", "alice", incident(), evidence())
    assert result["status"] == "recovered"
    assert result["target_version"] == "v2"
    assert result["before_error_rate"]["error_rate"] > 0.5  # type: ignore[index]
    assert result["after_error_rate"]["error_rate"] == 0.0  # type: ignore[index]
    assert all(item["persisted"] for item in result["test_orders"])  # type: ignore[union-attr]
    assert len(calls) == 1 and calls[0][1:] == ["scripts/deploy.py", "rollback"]


@pytest.mark.parametrize("case", ["missing_history", "wrong_service", "unallowlisted", "missing_telemetry", "insufficient_samples"])
def test_unsafe_rollback_is_recorded_without_running_command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, case: str) -> None:
    shop = setup_shop(tmp_path / "shop")
    rows = [deploy_record("v1", "a", timedelta(minutes=-10)), deploy_record("v2", "b", timedelta(minutes=-5))]
    selected_events = evidence()
    if case == "missing_history":
        (shop / ".deploy" / "changes.jsonl").unlink()
    elif case == "wrong_service":
        rows[-1]["services_changed"] = ["orders"]
        (shop / ".deploy" / "changes.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    elif case == "unallowlisted":
        monkeypatch.setattr(rollback, "ROLLBACK_COMMAND", ("python", "some_ai_command", "x"))
    elif case == "missing_telemetry":
        (shop / ".deploy" / "app" / "logs" / "gateway.jsonl").unlink()
    elif case == "insufficient_samples":
        (shop / ".deploy" / "app" / "logs" / "gateway.jsonl").write_text(json.dumps({"timestamp": at(), "event": "http_request_completed", "method": "POST", "path": "/orders", "status_code": 503}) + "\n", encoding="utf-8")
    monkeypatch.setattr(rollback.subprocess, "run", lambda *_args, **_kwargs: pytest.fail("unsafe command executed"))
    engine = create_engine(f"sqlite:///{tmp_path / f'{case}.sqlite'}")
    result = rollback.RollbackController(engine, shop).execute(f"incident-{case}", "alice", incident(), selected_events)
    assert result["status"] == "unsafe" and result["safety_reasons"]


def test_failed_command_never_reports_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shop = setup_shop(tmp_path / "shop")
    monkeypatch.setattr(rollback.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=1, stdout="", stderr="start failed"))
    controller = rollback.RollbackController(create_engine(f"sqlite:///{tmp_path / 'failure.sqlite'}"), shop)
    result = controller.execute("incident-failed", "alice", incident(), evidence())
    assert result["status"] == "rollback_failed"
    assert result["failure"]


def test_unexpected_rollback_target_fails_closed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shop = setup_shop(tmp_path / "shop")
    monkeypatch.setattr(rollback.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(
        returncode=0, stdout=json.dumps({"healthy": True, "restored_version": "v1"}), stderr="",
    ))
    controller = rollback.RollbackController(create_engine(f"sqlite:///{tmp_path / 'wrong-target.sqlite'}"), shop)
    result = controller.execute("incident-wrong-target", "alice", incident(), evidence())
    assert result["status"] == "rollback_failed"
    assert "did not restore the verified target" in result["failure"]


def test_failed_order_and_bad_post_rate_are_not_recovered(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shop = setup_shop(tmp_path / "shop")
    monkeypatch.setattr(rollback.subprocess, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=json.dumps({"healthy": True, "restored_version": "v2"}), stderr=""))
    def request(url: str, *, body: bytes | None = None, timeout: float = 5.0) -> tuple[int, dict[str, Any], dict[str, str]]:
        del url, timeout
        if body is None:
            return 200, {"status": "ready"}, {"X-Shop-Instance": "unit-test"}
        append_success_logs(shop)
        return 503, {}, {}
    monkeypatch.setattr(rollback, "_request", request)
    controller = rollback.RollbackController(create_engine(f"sqlite:///{tmp_path / 'order-failure.sqlite'}"), shop)
    result = controller.execute("incident-order-fail", "alice", incident(), evidence())
    assert result["status"] == "not_recovered"
    assert all(item["persisted"] is False for item in result["test_orders"])  # type: ignore[union-attr]


def test_duplicate_and_restart_enforce_one_durable_attempt(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shop = setup_shop(tmp_path / "shop")
    calls = 0
    def run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(returncode=1, stdout="", stderr="failed")
    monkeypatch.setattr(rollback.subprocess, "run", run)
    engine = create_engine(f"sqlite:///{tmp_path / 'attempt.sqlite'}")
    first = rollback.RollbackController(engine, shop)
    first.execute("incident-once", "alice", incident(), evidence())
    restarted = rollback.RollbackController(engine, shop)
    duplicate = restarted.execute("incident-once", "alice", incident(), evidence())
    assert duplicate["duplicate"] is True and restarted.get("incident-once")["status"] == "rollback_failed"  # type: ignore[index]
    assert calls == 1


def test_concurrent_attempts_claim_one_row(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shop = setup_shop(tmp_path / "shop")
    calls = 0
    def run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        nonlocal calls
        calls += 1
        return SimpleNamespace(returncode=1, stdout="", stderr="failed")
    monkeypatch.setattr(rollback.subprocess, "run", run)
    engine = create_engine(f"sqlite:///{tmp_path / 'concurrent.sqlite'}", connect_args={"timeout": 10})
    controller = rollback.RollbackController(engine, shop)
    def execute(_: int) -> dict[str, object]:
        return controller.execute("incident-race", "alice", incident(), evidence())
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(execute, range(2)))
    assert calls == 1
    assert sum(bool(result.get("duplicate")) for result in results) == 1


def test_missing_telemetry_and_zero_denominator_are_unknown(tmp_path: Path) -> None:
    result = rollback.error_rate(tmp_path / "missing.jsonl", datetime.now(UTC), datetime.now(UTC))
    assert result.error_rate is None and result.reason
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    result = rollback.error_rate(empty, datetime.now(UTC), datetime.now(UTC))
    assert result.error_rate is None and result.total_requests == 0 and result.reason


def test_readiness_header_check_is_case_insensitive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shop = setup_shop(tmp_path / "shop")
    def run(*_args: Any, **_kwargs: Any) -> SimpleNamespace:
        with (shop / ".deploy" / "changes.jsonl").open("a", encoding="utf-8") as history:
            history.write(json.dumps({
                **deploy_record("v4", "b", timedelta()), "action": "rollback", "restored_version": "v2",
            }) + "\n")
        return SimpleNamespace(returncode=0, stdout=json.dumps({"healthy": True, "restored_version": "v2"}), stderr="")
    monkeypatch.setattr(rollback.subprocess, "run", run)
    monkeypatch.setattr(rollback, "_request", lambda _url, *, body=None, timeout=5.0: (
        (200, {"status": "ready"}, {"x-shop-instance": "unit-test"}) if body is None else (503, {}, {})
    ))
    result = rollback.RollbackController(
        create_engine(f"sqlite:///{tmp_path / 'header.sqlite'}"), shop
    ).execute("incident-header", "alice", incident(), evidence())
    assert result["previous_healthy_version_running"] is True
    assert result["status"] == "recovery_unverified"  # test orders fail, despite valid readiness headers


def test_ai_command_text_is_never_executed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    shop = setup_shop(tmp_path / "shop")
    seen: list[list[str]] = []
    monkeypatch.setattr(rollback.subprocess, "run", lambda command, **_kwargs: (seen.append(command) or SimpleNamespace(returncode=1, stdout="", stderr="failed")))
    controller = rollback.RollbackController(create_engine(f"sqlite:///{tmp_path / 'ai.sqlite'}"), shop)
    report = {**incident(), "recommended_command": "Remove-Item -Recurse D:\\"}
    controller.execute("incident-ai", "alice", report, evidence())
    assert len(seen) == 1 and seen[0][1:] == ["scripts/deploy.py", "rollback"]
