import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from scripts import watch_cloudwatch

FIRED = datetime(2026, 12, 28, 10, 5, tzinfo=UTC)
INSTANCE = "i-0123456789abcdef0"


class FakeAws:
    """Answers like the AWS CLI; `states` gives the alarm's state on each check."""

    def __init__(self, states: list[tuple[str, datetime]]) -> None:
        self.states, self.calls = states, []

    def __call__(self, *args: str) -> dict[str, Any]:
        self.calls.append(args)
        if args[1] == "describe-alarms":
            state, since = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            return {"MetricAlarms": [{"StateValue": state, "StateTransitionedTimestamp": since.isoformat()}]}
        if args[1] == "filter-log-events":
            line = {
                "timestamp": (FIRED - timedelta(seconds=30)).isoformat(), "service": "gateway", "level": "INFO", "request_id": "r1",
                "event": "http_request_completed", "method": "POST", "path": "/orders", "status_code": 503, "duration_ms": 5.0,
            }
            return {"events": [
                {"logStreamName": "gateway", "message": json.dumps(line)}, {"logStreamName": "gateway", "message": "not json"},
            ]}
        return {"MetricDataResults": [
            {"Id": "cpu", "Timestamps": [FIRED.isoformat()], "Values": [3.5]}, {"Id": "memory", "Timestamps": [], "Values": []},
        ]}


class _Stop(Exception):
    pass


def _watch(aws: FakeAws, monkeypatch: pytest.MonkeyPatch, sleeps: int, fail_first: bool = False) -> list[tuple[list[dict[str, Any]], str]]:
    sent: list[tuple[list[dict[str, Any]], str]] = []
    left = [sleeps]
    failures = [fail_first]

    def start(_api: str, records: list[dict[str, Any]], key: str) -> str:
        if failures.pop() if failures else False:
            raise OSError("RootTrace is down")
        sent.append((records, key))
        return "job-1"

    def sleep(_seconds: float) -> None:
        left[0] -= 1
        if left[0] <= 0:
            raise _Stop

    monkeypatch.setattr(watch_cloudwatch, "start_analysis", start)
    with pytest.raises(_Stop):
        watch_cloudwatch.watch(aws, "http://test", INSTANCE, sleep=sleep, now=lambda: FIRED + timedelta(seconds=15))
    return sent


def test_missing_code_does_not_stop_the_analysis(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    def offline(command: list[str], **_options: object) -> None:
        raise watch_cloudwatch.subprocess.CalledProcessError(128, command)

    monkeypatch.setattr(watch_cloudwatch.subprocess, "run", offline)
    watch_cloudwatch.fetch_code()
    assert "Changed lines may be missing" in capsys.readouterr().err


def test_a_healthy_shop_starts_nothing_and_reads_no_logs(monkeypatch: pytest.MonkeyPatch) -> None:
    aws = FakeAws([("OK", FIRED)])
    assert _watch(aws, monkeypatch, 5) == []
    assert {call[1] for call in aws.calls} == {"describe-alarms"}


def test_one_alarm_starts_exactly_one_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _watch(FakeAws([("ALARM", FIRED)]), monkeypatch, 8)
    assert len(sent) == 1
    records, _ = sent[0]
    assert {record["cloudrca_record"] for record in records} == {"app.request_summary", "app.error", "aws.cloudwatch.metric"}
    assert all(record.get("instance_id", INSTANCE) == INSTANCE for record in records)


def test_a_second_alarm_starts_a_second_analysis(monkeypatch: pytest.MonkeyPatch) -> None:
    later = FIRED + timedelta(minutes=4)
    sent = _watch(FakeAws([("ALARM", FIRED), ("OK", later), ("ALARM", later)]), monkeypatch, 8)
    assert len({key for _, key in sent}) == len(sent) == 2


def test_a_retry_or_restart_reuses_the_same_key(monkeypatch: pytest.MonkeyPatch) -> None:
    after_failure = _watch(FakeAws([("ALARM", FIRED)]), monkeypatch, 8, fail_first=True)
    after_restart = _watch(FakeAws([("ALARM", FIRED)]), monkeypatch, 8)
    assert len(after_failure) == 1 and after_failure[0][1] == after_restart[0][1]
