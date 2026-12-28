"""An approved rollback: fixed safety rules, one attempt, and proof from test orders. The deploy tool is a small script."""

from __future__ import annotations

import json
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend.api import create_app
from cloudrca_backend.shop_rollback import Shop, load_shop, plan
from fastapi.testclient import TestClient

TOOL = """
import json, sys
from pathlib import Path
here = Path(__file__).parent
log = here / "calls"; log.write_text((log.read_text() if log.exists() else "") + " ".join(sys.argv[1:]) + "\\n")
history = json.loads((here / "history.json").read_text())
if sys.argv[1:] == ["history"]:
    for item in history: print(json.dumps(item))
elif sys.argv[1:] == ["rollback"]:
    mode = (here / "mode").read_text()
    if mode == "crash": sys.exit("Another deployment is running. password=hunter2secret")
    if mode == "fixes": (here / "broken").unlink()
    print(json.dumps({**history[-1], "version": "v3", "commit": "a" * 40, "action": "rollback", "restored_version": "v1", "healthy": True}))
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


def incident(client: TestClient, events: list[dict[str, Any]]) -> str:
    job = client.post("/api/v1/analysis-jobs", json={"payload": {}}).json()["job_id"]
    def save(kind: str, payload: dict[str, Any]) -> str:
        return str(client.post(f"/api/v1/analysis-jobs/{job}/artifacts?kind={kind}", json=payload).json()["artifact_id"])
    for event in events:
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
    assert calls(folder).count("rollback") == 1


@pytest.mark.parametrize(("mode", "message"), [("nothing", "test orders still fail"), ("crash", "Another deployment is running")])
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
    assert "rollback" not in calls(folder)


def test_an_approval_needs_a_name_and_a_configured_shop(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=shop[1]))
    path = f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback"
    assert approve(client, path, approver_name="  ").status_code == 422
    assert client.post(path, json={"approver_name": "Asha", "version": "v2", "command": "reboot"}).status_code == 422
    off = TestClient(create_app(tmp_path / "jobs.sqlite3"))
    assert off.get(path).json()["state"] == "off" and approve(off, path).status_code == 409


def test_a_restart_during_a_rollback_asks_for_an_engineer(tmp_path: Path, shop: tuple[Path, Shop]) -> None:
    from cloudrca_backend.api import JobRepository

    assert JobRepository(tmp_path / "jobs.sqlite3").claim_rollback("incident-one", "Asha")
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", shop=shop[1]))
    status = client.get(f"/api/v1/incidents/{incident(client, [failure(11)])}/rollback").json()
    assert status["state"] == "not_recovered" and "Check the shop" in status["detail"]["message"]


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
