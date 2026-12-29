"""An approved rollback: fixed safety rules, one attempt, and proof from test orders. The deploy tool is a small script."""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend import api
from cloudrca_backend.api import create_app
from cloudrca_backend.shop_rollback import Shop, load_shop, plan
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

TOOL = """
import json, sys
from pathlib import Path
here = Path(__file__).parent
log = here / "calls"; log.write_text((log.read_text() if log.exists() else "") + " ".join(sys.argv[1:]) + "\\n")
history = json.loads((here / "history.json").read_text())
if sys.argv[1:] == ["history"]:
    for item in history: print(json.dumps(item))
elif sys.argv[1:] == ["rollback", history[-1]["commit"]]:
    mode = (here / "mode").read_text()
    if mode == "crash": sys.exit("Another deployment is running. password=hunter2secret")
    if mode == "fixes": (here / "broken").unlink()
    print(json.dumps({**history[-1], "version": "v3", "commit": "a" * 40, "action": "rollback", "restored_version": "v1",
                      "previous_commit": "c" * 40 if mode == "other" else history[-1]["commit"], "healthy": True}))
else: sys.exit("unexpected")
"""


def change(number: int, minute: int, services: list[str], **extra: Any) -> dict[str, Any]:
    return {"version": f"v{number}", "commit": "ab"[number - 1] * 40, "action": "deploy", "healthy": True, "author": "Dev",
            "summary": "Change", "deployed_at": f"2026-12-28T18:{minute:02d}:00.000Z", "services_changed": services, **extra}


def failure(minute: int, message: str = "order_persistence_failed", service: str = "orders") -> dict[str, Any]:
    return {"event_id": f"e{minute}{message}", "timestamp": f"2026-12-28T18:{minute:02d}:30Z", "service": service,
            "message": message, "metadata": {"record_kind": "app.error"}}


REPORT = {"incident_id": "incident-one", "confidence": {"score": 0.85}, "root_cause_component": {"component_id": "orders"},
          "remediations": [{"action": "rm -rf /"}]}
HISTORY = [change(1, 0, ["orders", "gateway"]), change(2, 10, ["orders"])]


def failed_checks(report: dict[str, Any], events: list[dict[str, Any]], history: list[dict[str, Any]]) -> list[object]:
    decision = plan(report, events, history)
    failed = [item["name"] for item in decision["checks"] if not item["passed"]]  # type: ignore[attr-defined]
    assert decision["safe"] is (not failed)
    return failed


def test_a_new_failure_right_after_a_matching_deployment_is_safe_to_undo() -> None:
    assert failed_checks(REPORT, [failure(11)], HISTORY) == []
    # A stopped service logs nothing itself; its caller does, and the report names the stopped one.
    assert failed_checks(REPORT, [failure(11, service="gateway")], HISTORY) == []


@pytest.mark.parametrize(("report", "events", "history", "expected"), [
    ({**REPORT, "confidence": {"score": 0.6}}, [failure(11)], HISTORY, ["Strong evidence"]),
    (REPORT, [failure(9), failure(11)], HISTORY, ["Recent deployment", "Deployment matches the failure"]),  # began before it
    (REPORT, [failure(11)], [change(1, 0, ["orders"]), change(2, 10, ["inventory"])], ["Recent deployment", "Deployment matches the failure"]),
    (REPORT, [failure(59)], [change(1, 0, ["orders"]), {**change(2, 10, ["orders"]), "deployed_at": "2026-12-28T17:30:00Z"}], ["Recent deployment"]),
    (REPORT, [failure(11)], [HISTORY[0], {**HISTORY[1], "action": "rollback"}], ["Recent deployment"]),
    (REPORT, [failure(11)], [{**HISTORY[0], "healthy": False}, HISTORY[1]], ["Earlier working version"]),
    (REPORT, [failure(11)], [], ["Recent deployment"]),
])
def test_anything_else_is_left_to_an_engineer(
    report: dict[str, Any], events: list[dict[str, Any]], history: list[dict[str, Any]], expected: list[str]
) -> None:
    assert failed_checks(report, events, history) == expected


@pytest.fixture
def shop(tmp_path: Path) -> Iterator[tuple[Path, Shop]]:
    folder = tmp_path / "shop"
    folder.mkdir()
    (folder / "tool.py").write_text(TOOL)
    (folder / "history.json").write_text(json.dumps(HISTORY))
    (folder / "mode").write_text("fixes")
    (folder / "broken").touch()

    class Orders(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(503 if (folder / "broken").exists() else 201)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None: ...

    server = HTTPServer(("127.0.0.1", 0), Orders)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield folder, Shop((sys.executable, str(folder / "tool.py")), f"http://127.0.0.1:{server.server_port}")
    server.shutdown()
    server.server_close()


def incident(client: TestClient, events: list[dict[str, Any]], others: list[dict[str, Any]] | None = None) -> str:
    job = client.post("/api/v1/analysis-jobs", json={"payload": {}}).json()["job_id"]
    def save(kind: str, payload: dict[str, Any]) -> str:
        return str(client.post(f"/api/v1/analysis-jobs/{job}/artifacts?kind={kind}", json=payload).json()["artifact_id"])
    for event in [*events, *(others or [])]:
        save("event", event)
    save("report", REPORT)
    return save("incident", {"incident_id": "incident-one", "event_ids": [event["event_id"] for event in events]})


def calls(folder: Path) -> list[str]:
    return (folder / "calls").read_text().splitlines() if (folder / "calls").exists() else []


def approve(client: TestClient, path: str, **changes: str) -> Any:
    return client.post(path, json={"approver_name": "Asha", "version": "v2", **changes})


def test_approval_rolls_back_once_and_proves_recovery(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    folder, target = shop
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=target))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    ready = client.get(path).json()
    assert ready["state"] == "ready" and ready["detail"]["change"]["version"] == "v2"
    assert calls(folder) == ["history"], "looking at an incident must never change the shop"

    assert approve(client, path).status_code == 202
    done = client.get(path).json()
    assert (done["state"], done["approved_by"]) == ("recovered", "Asha")
    assert done["detail"]["orders_before"] == [503] * 3 and done["detail"]["orders_after"] == [201] * 3
    # The same logs analyzed again are the same incident, so there is no second attempt.
    again = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    assert approve(client, path).status_code == approve(client, again).status_code == 409
    assert [call for call in calls(folder) if call != "history"] == ["rollback " + "b" * 40]


@pytest.mark.parametrize(("mode", "message"), [
    ("nothing", "test orders still fail"), ("crash", "Another deployment is running"), ("other", "different commit"),
])
def test_a_failed_recovery_is_reported_and_not_repeated(tmp_path: Path, shop: tuple[Path, Shop], mode: str, message: str) -> None:
    folder, target = shop
    (folder / "mode").write_text(mode)
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=target))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    approve(client, path)
    done = client.get(path).json()
    assert done["state"] == "not_recovered" and message in done["detail"]["message"]
    assert "hunter2secret" not in json.dumps(done)
    assert approve(client, path).status_code == 409


def test_unsafe_outdated_or_unneeded_approvals_change_nothing(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    folder, target = shop
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=target))
    path = f"/api/v1/incidents/{incident(client, [failure(9)])}/rollback"
    assert client.get(path).json()["state"] == "unsafe"
    approve(client, path)  # the server checks again, whatever the button showed
    assert client.get(path).json()["state"] == "blocked"

    other = TestClient(create_app(tmp_path / "other.sqlite3", shop=target))
    path = f"/api/v1/incidents/{incident(other, [failure(11)])}/rollback"
    approve(other, path, version="v1")
    assert "newer version" in other.get(path).json()["detail"]["message"]
    (folder / "broken").unlink()
    assert approve(other, path).status_code == 202  # nothing was changed, so it may be approved again
    assert "not failing now" in other.get(path).json()["detail"]["message"]
    assert set(calls(folder)) == {"history"}


def test_an_approval_needs_a_name_and_a_configured_shop(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=shop[1]))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    assert approve(client, path, approver_name="  ").status_code == 422
    assert client.post(path, json={"approver_name": "Asha", "version": "v2", "command": "reboot"}).status_code == 422
    off = TestClient(create_app(tmp_path / "jobs.sqlite3"))
    assert off.get(path).json()["state"] == "off" and approve(off, path).status_code == 409


def test_a_rollback_that_stopped_midway_asks_for_an_engineer(
    tmp_path: Path, shop: tuple[Path, Shop], monkeypatch: pytest.MonkeyPatch
) -> None:
    assert api.JobRepository(tmp_path / "jobs.sqlite3").claim_rollback("incident-one", "Asha")
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=shop[1]))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    assert client.get(path).json()["state"] == "running", "another process may still be working on it"
    monkeypatch.setattr(api, "ROLLBACK_LIMIT", timedelta(0))
    status = client.get(path).json()
    assert approve(client, path).status_code == 409
    assert status["state"] == "unknown" and "Check the shop" in status["detail"]["message"]
    api.JobRepository(tmp_path / "jobs.sqlite3").finish_rollback("incident-one", "recovered", {})
    assert client.get(path).json()["state"] == "recovered", "a slow attempt still reports its real result"


def test_an_error_seen_before_the_deployment_in_another_incident_is_not_new(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=shop[1]))
    shown = client.get(f"/api/v1/incidents/{incident(client, [failure(11)], others=[failure(2)])}/rollback").json()
    assert shown["state"] == "unsafe"


def test_versions_removed_by_a_rollback_do_not_count_as_working() -> None:
    history = [
        change(1, 0, ["orders"]), change(2, 1, ["orders"]),
        {**change(1, 2, ["orders"]), "version": "v3", "action": "rollback", "restored_version": "v1", "healthy": False},
        {**change(2, 10, ["orders"]), "version": "v4", "commit": "c" * 40},
    ]
    assert failed_checks(REPORT, [failure(11)], history) == ["Earlier working version"]


def test_a_blocked_approval_can_be_retried_once_the_tool_answers(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    folder, target = shop
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=target))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    (folder / "history.json").write_text("not json")
    approve(client, path)
    assert client.get(path).json()["state"] == "blocked"
    (folder / "history.json").write_text(json.dumps(HISTORY))
    shown = client.get(path).json()
    assert (shown["state"], shown["approved_by"], shown["detail"]["change"]["version"]) == ("blocked", "Asha", "v2")
    approve(client, path)
    assert client.get(path).json()["state"] == "recovered"


def test_a_busy_database_does_not_lose_the_result(
    tmp_path: Path, shop: tuple[Path, Shop], monkeypatch: pytest.MonkeyPatch
) -> None:
    save, failures = api.JobRepository.finish_rollback, [1, 1]

    def busy(self: api.JobRepository, *args: Any) -> None:
        if failures:
            failures.pop()
            raise OperationalError("update", {}, Exception("database is locked"))
        save(self, *args)

    monkeypatch.setattr(api.JobRepository, "finish_rollback", busy)
    monkeypatch.setattr(api.time, "sleep", lambda _seconds: None)
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=shop[1]))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    approve(client, path)
    assert client.get(path).json()["state"] == "recovered"


def test_a_result_that_can_never_be_saved_is_logged_and_shown_as_unknown(
    tmp_path: Path, shop: tuple[Path, Shop], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_args: Any) -> None:
        raise OperationalError("update", {}, Exception("disk is full"))

    monkeypatch.setattr(api.JobRepository, "finish_rollback", broken)
    monkeypatch.setattr(api.time, "sleep", lambda _seconds: None)
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=shop[1]))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    with capture_logs() as logs:
        approve(client, path)
    assert [item["event"] for item in logs if "rollback" in item["event"]] == ["shop_rollback_not_saved"] * 4 + ["shop_rollback_result_lost"]
    monkeypatch.setattr(api, "ROLLBACK_LIMIT", timedelta(0))
    assert client.get(path).json()["state"] == "unknown"


@pytest.mark.parametrize("wrong", [{"services_changed": None}, {"deployed_at": None}, {"deployed_at": "soon"}, {"commit": "--help"}])
def test_malformed_change_records_are_never_trusted(tmp_path: Path, shop: tuple[Path, Shop], wrong: dict[str, Any]) -> None:
    folder, target = shop
    (folder / "history.json").write_text(json.dumps([HISTORY[0], {**HISTORY[1], **wrong}]))
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=target))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    assert client.get(path).json()["state"] == "unavailable"
    approve(client, path)
    assert client.get(path).json()["state"] == "blocked"


def test_cut_off_history_is_never_trusted(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    folder, target = shop
    (folder / "tool.py").write_text("print('{\"version\": \"v1\"')")
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=target))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    assert client.get(path).json()["state"] == "unavailable"


def test_settings_turn_rollback_on_only_when_complete() -> None:
    assert load_shop({}) is None
    ready = load_shop({"CLOUDRCA_SHOP_DEPLOY_COMMAND": "python 'my tool.py'", "CLOUDRCA_SHOP_URL": "http://localhost:8080/"})
    assert ready == Shop(("python", "my tool.py"), "http://localhost:8080")
    with pytest.raises(ValueError, match="both"):
        load_shop({"CLOUDRCA_SHOP_DEPLOY_COMMAND": "python tool.py"})


def test_the_shops_change_records_are_ready_before_each_analysis(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    folder, target = shop
    repository = api.JobRepository(tmp_path / "jobs.sqlite3")
    commits: list[str | None] = []

    def analysis(payload: dict[str, object]) -> api.AnalysisResult:
        found = repository.latest_deployment("orders", datetime(2026, 12, 28, tzinfo=UTC), datetime(2026, 12, 28, 18, 11, tzinfo=UTC))
        commits.append(found.commit if found else None)
        return api.AnalysisResult()

    (folder / "history.json").write_text(json.dumps([{**item, "service": "shop", "files_changed": ["orders/app.py"]} for item in HISTORY]))
    api.with_shop_deployments(analysis, repository, target)({})
    # A paused shop or a damaged record must never stop an analysis.
    (folder / "history.json").write_text("broken")
    api.with_shop_deployments(analysis, repository, target)({})
    (folder / "history.json").write_text(json.dumps(HISTORY))
    api.with_shop_deployments(analysis, repository, target)({})
    assert commits == ["b" * 40] * 3
