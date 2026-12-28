"""Secrets in logs never reach a prompt, a stored result or the live store; evidence stays intact."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend.live_intake import LiveIntake, records_table
from cloudrca_backend.pipeline import RcaPipeline
from cloudrca_backend.redaction import redact, redact_text
from cloudrca_backend.routing import load_routing_config
from sqlalchemy import create_engine, select

ROUTING = load_routing_config(Path(__file__).resolve().parents[2] / "config" / "routing" / "aiops2025.yaml")
FAKE = {  # made-up values, none of them real
    "password": "hunter2-fake", "bearer": "fake.bearer.value123", "url": "fake-db-pass", "aws": "AKIAFAKEFAKEFAKE1234",
    "email": "asha.fake@example.com", "phone": "+91 98765 43210", "field": "fake-session-value",
}
MESSAGE = (
    f"login failed password={FAKE['password']} Authorization: Bearer {FAKE['bearer']} "
    f"postgresql://shop:{FAKE['url']}@db:5432/shop key {FAKE['aws']} user {FAKE['email']} phone {FAKE['phone']}"
)


def record(number: int, **changes: object) -> dict[str, object]:
    return {
        "cloudrca_record": "app.error", "source": "test", "event_id": f"evt-{number}", "timestamp": f"2026-12-28T10:00:0{number}Z",
        "level": "ERROR", "reported_by": "database", "service": "orders", "instance_id": "i-0b89375c554e3aeac", "database_id": "orders-db",
        "error_class": "OperationalError", "message": MESSAGE, "request_id": "555-123-4567", "observed_fields": {"session_token": FAKE["field"]},
        **changes,
    }


def test_secrets_never_reach_a_prompt_or_a_result(scripted_jcode: Any, agents_for: Callable[..., Any]) -> None:
    content = "\n".join(json.dumps(item) for item in (record(1), record(2), record(3), record(4, level="not-a-level"))).encode()
    transport = scripted_jcode()
    result = RcaPipeline(lambda _: ("live.jsonl", content), lambda: agents_for(transport), ROUTING)({"dataset_id": "d"})
    prompts = json.dumps(transport.prompts)
    assert transport.prompts["database"] and transport.prompts["main_rca"] and "login failed" in prompts
    everything = prompts + json.dumps([payload for _, payload in result.artifacts], default=str)
    assert [name for name, value in FAKE.items() if value in everything] == []


def test_live_records_are_stored_without_secrets() -> None:
    engine = create_engine("sqlite://")
    LiveIntake(engine).receive("shop", [record(1)], datetime(2026, 12, 28, 10, 1, tzinfo=UTC))
    with engine.connect() as connection:
        stored = str(connection.execute(select(records_table.c.record)).scalar())
    assert "login failed" in stored and [name for name, value in FAKE.items() if value in stored] == []


def test_ids_timestamps_and_measurements_are_unchanged() -> None:
    kept = {
        "event_id": "evt-1", "request_id": "555-123-4567", "traceID": "555-123-4567", "timestamp": "2026-12-28T10:00:00.123+05:30",
        "@timestamp": "2026-12-28T10:00:00Z", "duration_ms": 9876543210, "token_count": 12, "instance": "10.0.0.12:9100",
        "message": "used 7516192768 bytes in 1766916000 at 2026-12-28 10:00:00 by 3f2b8c1e-4123-456-7890-aabbccddeeff on 10.0.0.12",
    }
    assert redact(kept) == kept


@pytest.mark.parametrize(("text", "hidden"), [
    ('{"password": "two words"}', '{"password": ***}'),
    ("api_key='abc' next=1", "api_key=*** next=1"),
    ("GET /reset?token=abc123&page=2", "GET /reset?token=***&page=2"),
    ("call 080-555-0100 or 555-123-4567 in 080 ms", "call *** or *** in 080 ms"),
    ("mobile: 9876543210", "mobile: ***"),
])
def test_common_forms_are_hidden(text: str, hidden: str) -> None:
    assert redact_text(text) == hidden
