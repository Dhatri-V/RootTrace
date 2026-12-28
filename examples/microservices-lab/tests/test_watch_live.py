import json
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from scripts import watch_live

NOW = datetime(2026, 12, 13, 10, 0, 0, tzinfo=UTC)


def _write(path: Path, statuses: list[int], at: datetime = NOW) -> None:
    lines = [
        json.dumps({
            "timestamp": (at + timedelta(milliseconds=i)).isoformat().replace("+00:00", "Z"), "service": "orders",
            "level": "INFO", "request_id": f"r{i}", "event": "http_request_completed", "method": "POST",
            "path": "/orders", "status_code": status, "duration_ms": 5.0,
        })
        for i, status in enumerate(statuses)
    ]
    path.write_text("".join(line + "\n" for line in lines))


class _Stop(Exception):
    pass


def _run(log: Path, monkeypatch: pytest.MonkeyPatch, ticks: int, on_tick=None, once: bool = False) -> list[list[dict]]:
    """Watch with a fake clock that stops after `ticks` sleeps; return what was sent."""
    sent: list[list[dict]] = []
    clock = [NOW]
    slept = [0]
    monkeypatch.setattr(watch_live, "start_analysis", lambda api, records: sent.append(list(records)) or "job-1")

    def sleep(seconds: float) -> None:
        slept[0] += 1
        clock[0] += timedelta(seconds=seconds)
        if on_tick:
            on_tick(slept[0])
        if slept[0] >= ticks:
            raise _Stop

    try:
        watch_live.watch(
            [log], "http://test", errors=3, settle=10, cooldown=300, once=once, sleep=sleep, now=lambda: clock[0]
        )
    except _Stop:
        pass
    return sent


def test_healthy_or_few_errors_never_start_an_analysis(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "orders.jsonl"
    _write(log, [201, 201, 503, 503])
    assert _run(log, monkeypatch, ticks=5) == []


def test_errors_start_one_analysis_and_the_cooldown_prevents_a_second(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "orders.jsonl"
    _write(log, [201, 503, 503, 503])
    sent = _run(log, monkeypatch, ticks=8)
    assert len(sent) == 1
    text = json.dumps(sent[0])
    assert {record["instance_id"] for record in sent[0]} == {"local:lab-host"}
    assert "exhaustion" not in text and '"scenario": "live"' in text  # nothing names the fault


def test_home_folder_in_a_traceback_is_not_sent(tmp_path: Path) -> None:
    log = tmp_path / "orders.jsonl"
    log.write_text(json.dumps({
        "timestamp": "2026-12-13T10:00:00Z", "service": "orders", "level": "ERROR", "request_id": "r1",
        "event": "order_persistence_failed", "exception": f'File "{Path.home() / "app.py"}", line 1\nValueError: broken',
    }) + "\n")
    records, errors = watch_live.collect_window([log], NOW, NOW + timedelta(seconds=1))
    assert errors == 1 and "ValueError" in json.dumps(records)
    assert str(Path.home()) not in json.dumps(records)


def test_errors_from_before_the_watch_started_are_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "orders.jsonl"
    _write(log, [503] * 5, at=NOW - timedelta(seconds=30))
    assert _run(log, monkeypatch, ticks=5) == []


def test_missing_or_half_written_logs_are_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = tmp_path / "orders.jsonl"

    def on_tick(tick: int) -> None:
        if tick == 1:
            log.write_text('{"timestamp": "2026-12')
        if tick == 2:
            _write(log, [503] * 3)

    assert len(_run(log, monkeypatch, ticks=20, on_tick=on_tick, once=True)) == 1


def test_start_analysis_uploads_the_records_then_starts_the_job() -> None:
    calls: list[tuple[str, bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            calls.append((self.path, self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"dataset_id": "d1"} if self.path.endswith("datasets") else {"job_id": "j1"}).encode()
            self.send_response(201)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args: object) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        assert watch_live.start_analysis(f"http://127.0.0.1:{server.server_port}", [{"event_id": "a"}]) == "j1"
    finally:
        server.shutdown()
        server.server_close()
    assert [path for path, _ in calls] == ["/api/v1/datasets", "/api/v1/datasets/d1/analysis"]
    assert b'{"event_id": "a"}\n' in calls[0][1]
