"""The lab sender: every log line is sent, and a failed batch is sent again."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from scripts import send_live

START = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)


class Stop(Exception):
    pass


def test_each_error_is_sent_once_and_a_failed_batch_is_retried(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log, tick, sent, calls = tmp_path / "orders.jsonl", [0], [], [0]
    log.write_text("")

    def sleep(_: float) -> None:
        tick[0] += 1
        if tick[0] > 5:
            raise Stop
        with log.open("a") as out:
            out.write(json.dumps({
                "timestamp": (START + timedelta(seconds=tick[0] * 5 - 1)).isoformat().replace("+00:00", "Z"), "service": "orders",
                "level": "ERROR", "request_id": f"r{tick[0]}", "event": "order_failed", "exception": "ValueError: broken",
            }) + "\n")

    def post(_: str, key: str, records: list[dict[str, object]]) -> dict[str, object]:
        calls[0] += 1
        if calls[0] == 2:
            raise OSError("RootTrace is restarting")
        assert key == "key"
        sent.extend(str(item["event_id"]) for item in records if item["cloudrca_record"] == "app.error")
        return {"analysis_job_id": None}

    monkeypatch.setattr(send_live, "post_records", post)
    with pytest.raises(Stop):
        send_live.send([log], "http://test", "key", every=5, sleep=sleep, now=lambda: START + timedelta(seconds=tick[0] * 5))
    assert len(sent) == len(set(sent)) == 5
