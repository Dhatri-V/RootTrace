from __future__ import annotations

import socket
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import urlopen

import pytest
from scripts.faults import database_exhaustion, injected_latency, service_crash
from scripts.faults._common import port_is_available


def test_port_check_rejects_a_port_with_an_active_listener() -> None:
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen()

    try:
        assert not port_is_available(listener.getsockname()[1])
    finally:
        listener.close()


def test_service_crash_rejects_port_mismatch_before_starting_process(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        ["service_crash.py", "--service", "orders", "--port", "8002", "--apply"],
    )
    monkeypatch.setattr(
        service_crash,
        "_start_service",
        lambda *args: pytest.fail(
            f"mismatched service port must be rejected before startup: {args!r}"
        ),
    )

    with pytest.raises(SystemExit) as error:
        service_crash.main()

    assert error.value.code == 2
    assert "does not match" in capsys.readouterr().err


def test_injected_latency_rejects_port_mismatch_before_healthcheck(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "injected_latency.py",
            "--service",
            "orders",
            "--target-port",
            "8002",
            "--apply",
        ],
    )
    monkeypatch.setattr(
        injected_latency,
        "service_healthcheck",
        lambda *args: pytest.fail(
            f"mismatched service port must be rejected before healthcheck: {args!r}"
        ),
    )

    with pytest.raises(SystemExit) as error:
        injected_latency.main()

    assert error.value.code == 2
    assert "does not match" in capsys.readouterr().err


def test_latency_proxy_handles_concurrent_requests_independently() -> None:
    state = {"arrivals": 0}
    state_lock = threading.Lock()
    both_requests_arrived = threading.Event()

    class GatedHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            with state_lock:
                state["arrivals"] += 1
                if state["arrivals"] == 2:
                    both_requests_arrived.set()

            ready = both_requests_arrived.wait(timeout=2)
            body = b"ok" if ready else b"requests were serialized"
            self.send_response(200 if ready else 504)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), GatedHandler)
    proxy = injected_latency._make_server(
        0,
        upstream.server_port,
        1,
    )
    upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
    proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
    upstream_thread.start()
    proxy_thread.start()

    def request_proxy() -> tuple[int, bytes]:
        with urlopen(f"http://127.0.0.1:{proxy.server_port}/healthz", timeout=4) as response:
            return response.status, response.read()

    try:
        assert isinstance(proxy, ThreadingHTTPServer)
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: request_proxy(), range(2)))

        assert both_requests_arrived.is_set()
        assert results == [(200, b"ok"), (200, b"ok")]
    finally:
        proxy.shutdown()
        proxy.server_close()
        proxy_thread.join(timeout=3)
        upstream.shutdown()
        upstream.server_close()
        upstream_thread.join(timeout=3)


class _FakeClock:
    def __init__(self) -> None:
        self.current = 0.0

    def monotonic(self) -> float:
        return self.current

    def sleep(self, seconds: float) -> None:
        self.current += seconds


def _stub_pool_fault_control(
    monkeypatch: pytest.MonkeyPatch,
    *,
    interrupt: bool = False,
) -> list[str]:
    calls: list[str] = []
    clock = _FakeClock()

    def request(
        service: str,
        method: str,
        fault_id: str | None = None,
        payload: dict[str, object] | None = None,
        *,
        timeout: float = 3.0,
    ) -> dict[str, object]:
        calls.append(method)
        if method == "POST":
            assert payload is not None
            return {
                "fault_id": payload["fault_id"],
                "status": "starting",
                "pool_size": 2,
                "acquire_timeout_seconds": 1.0,
            }
        if method == "GET":
            return {"status": "active"}
        return {"status": "released"}

    def sleep(seconds: float) -> None:
        if interrupt:
            raise KeyboardInterrupt
        clock.sleep(seconds)

    monkeypatch.setattr(database_exhaustion.sys, "argv", [
        "database_exhaustion.py", "--service", "orders", "--duration", "1", "--apply"
    ])
    monkeypatch.setattr(database_exhaustion, "_control_request", request)
    monkeypatch.setattr(database_exhaustion, "service_healthcheck", lambda service, port: True)
    monkeypatch.setattr(
        database_exhaustion,
        "time",
        type("FakeTime", (), {"monotonic": staticmethod(clock.monotonic), "sleep": staticmethod(sleep)})(),
    )
    return calls


def test_database_pool_fault_releases_connections_after_duration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_pool_fault_control(monkeypatch)

    assert database_exhaustion.main() == 0
    assert calls == ["POST", "GET", "DELETE"]


def test_database_pool_fault_requests_release_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_pool_fault_control(monkeypatch, interrupt=True)

    assert database_exhaustion.main() == 130
    assert calls == ["POST", "GET", "DELETE"]


def test_all_fault_scripts_default_to_dry_run_without_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        service_crash,
        "_start_service",
        lambda *args: pytest.fail("service_crash dry-run must not start a service"),
    )
    monkeypatch.setattr(
        injected_latency,
        "_make_server",
        lambda *args: pytest.fail("injected_latency dry-run must not start a proxy"),
    )
    monkeypatch.setattr(
        database_exhaustion,
        "_control_request",
        lambda *args, **kwargs: pytest.fail("database_exhaustion dry-run must not call API"),
    )

    monkeypatch.setattr(sys, "argv", ["service_crash.py", "--service", "inventory", "--port", "8002"])
    assert service_crash.main() == 0
    assert "Dry run" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["injected_latency.py", "--service", "orders", "--target-port", "8001"])
    assert injected_latency.main() == 0
    assert "Dry run" in capsys.readouterr().out

    monkeypatch.setattr(sys, "argv", ["database_exhaustion.py", "--service", "orders"])
    assert database_exhaustion.main() == 0
    assert "Dry run" in capsys.readouterr().out


def test_service_crash_restores_child_process_on_interrupt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _FakeProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    started = iter([_FakeProcess(1001), _FakeProcess(1002)])
    monkeypatch.setattr(
        sys,
        "argv",
        ["service_crash.py", "--service", "inventory", "--port", "8002", "--duration", "5", "--apply"],
    )

    def start_service(*args: object) -> _FakeProcess:
        events.append("start")
        return next(started)

    def stop_process(process: _FakeProcess) -> None:
        events.append(f"stop:{process.pid}")

    monkeypatch.setattr(service_crash, "_start_service", start_service)
    monkeypatch.setattr(service_crash, "_stop_owned_process", stop_process)
    monkeypatch.setattr(service_crash.time, "sleep", lambda _s: (_ for _ in ()).throw(KeyboardInterrupt()))

    assert service_crash.main() == 130
    assert events == ["start", "stop:1001", "start"]


def test_service_crash_restores_child_process_on_interrupt_during_initial_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    class _FakeProcess:
        def __init__(self, pid: int) -> None:
            self.pid = pid

    started = iter([_FakeProcess(1001), _FakeProcess(1002)])
    stop_calls = 0

    def interrupt_initial_stop(process: _FakeProcess) -> None:
        nonlocal stop_calls
        stop_calls += 1
        events.append(f"stop:{process.pid}")
        if stop_calls == 1:
            raise KeyboardInterrupt

    monkeypatch.setattr(
        sys,
        "argv",
        ["service_crash.py", "--service", "inventory", "--port", "8002", "--duration", "5", "--apply"],
    )

    def start_service(*args: object) -> _FakeProcess:
        events.append("start")
        return next(started)

    monkeypatch.setattr(service_crash, "_start_service", start_service)
    monkeypatch.setattr(service_crash, "_stop_owned_process", interrupt_initial_stop)

    assert service_crash.main() == 130
    assert events == ["start", "stop:1001", "stop:1001", "start"]
