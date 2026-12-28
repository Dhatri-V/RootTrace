from __future__ import annotations

import asyncio
import io
import json
import logging
from types import SimpleNamespace

import pytest
from common import observability
from fastapi import FastAPI
from starlette.types import Message, Scope


@pytest.mark.parametrize(
    ("clock_values", "expected_duration_ms"),
    [((10.0, 10.025), 25.0), ((5.0, 4.0), 0.0)],
)
def test_request_log_contains_nonnegative_millisecond_duration_and_request_id(
    monkeypatch: pytest.MonkeyPatch,
    clock_values: tuple[float, float],
    expected_duration_ms: float,
) -> None:
    readings = iter(clock_values)
    monkeypatch.setattr(
        observability,
        "time",
        SimpleNamespace(perf_counter=lambda: next(readings)),
    )

    app = FastAPI()

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    observability.install_request_logging(app, "duration-test")
    logger = logging.getLogger("duration-test")
    original_level = logger.level
    original_propagate = logger.propagate
    output = io.StringIO()
    handler = logging.StreamHandler(output)
    handler.setFormatter(observability.JsonFormatter("duration-test"))
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)

    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/healthz",
        "raw_path": b"/healthz",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"x-request-id", b"duration-request"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent: list[Message] = []
    received_request = False

    async def receive() -> Message:
        nonlocal received_request
        if not received_request:
            received_request = True
            return {"type": "http.request", "body": b"", "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)

    try:
        asyncio.run(app(scope, receive, send))
    finally:
        logger.removeHandler(handler)
        logger.setLevel(original_level)
        logger.propagate = original_propagate
        handler.close()

    record = json.loads(output.getvalue())
    assert record["event"] == "http_request_completed"
    assert record["request_id"] == "duration-request"
    assert record["duration_ms"] == pytest.approx(expected_duration_ms)
    assert record["duration_ms"] >= 0

    response_start = next(message for message in sent if message["type"] == "http.response.start")
    assert (b"x-request-id", b"duration-request") in response_start["headers"]
