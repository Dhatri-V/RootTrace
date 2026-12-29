"""Watch live lab logs and start a RootTrace analysis by itself when errors rise (standard library only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.collect_jsonl import CollectionInputError, Record, collect_records  # noqa: E402

LOOKBACK = timedelta(seconds=60)
SUMMARY_SECONDS = 10


def _whole_second(value: datetime) -> datetime:
    return value.replace(microsecond=0)


def collect_window(logs: Sequence[Path], start: datetime, now: datetime) -> tuple[list[Record], int]:
    """Return the records from start until now, and how many of them are errors."""
    # The scenario label stays neutral: naming the fault here would hand the AI the answer.
    result = collect_records(
        logs, scenario="live", start=_whole_second(start), end=_whole_second(now) + timedelta(seconds=1),
        window_seconds=SUMMARY_SECONDS,
    )
    # The computer name and home folder (which holds the username) must not reach the AI provider.
    home = json.dumps(str(Path.home()))[1:-1]
    records = [json.loads(json.dumps(record).replace(home, "~")) for record in result.records]
    for record in records:
        if "instance_id" in record:
            record["instance_id"] = "local:lab-host"
    return records, result.counts["app.error"]


def _post(url: str, body: bytes = b"", content_type: str = "application/json", key: str | None = None) -> dict[str, object]:
    headers = {"Content-Type": content_type, **({"Idempotency-Key": key} if key else {})}
    if os.environ.get("ROOTTRACE_API_KEY"):  # needed once RootTrace has its login turned on
        headers["X-API-Key"] = os.environ["ROOTTRACE_API_KEY"]
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("RootTrace returned an unexpected response")
    return payload


def start_analysis(api: str, records: Sequence[Record], key: str | None = None) -> str:
    """Upload the records and start one analysis job; return its ID. The same key always returns the same job."""
    boundary = uuid4().hex
    lines = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="live.jsonl"\r\n'
        f"Content-Type: application/x-ndjson\r\n\r\n{lines}\r\n--{boundary}--\r\n"
    ).encode()
    dataset = _post(f"{api}/api/v1/datasets", body, f"multipart/form-data; boundary={boundary}", key)
    job = _post(f"{api}/api/v1/datasets/{dataset['dataset_id']}/analysis", key=key)
    return str(job["job_id"])


def watch(
    logs: Sequence[Path],
    api: str,
    *,
    errors: int,
    settle: float,
    cooldown: float,
    once: bool = False,
    poll: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Poll the logs; when enough errors appear, wait for the failure to develop, then send that window once."""
    earliest = now()  # older log lines are history, not a live failure
    last_problem = ""
    print(f"Watching {len(logs)} live logs. An analysis starts after {errors} errors.", flush=True)
    while True:
        try:
            count = collect_window(logs, max(earliest, now() - LOOKBACK), now())[1]
            if count >= errors:
                print(f"{count} errors found. Collecting {settle:g}s more of live logs...", flush=True)
                sleep(settle)
                end = now()
                records, count = collect_window(logs, max(earliest, end - LOOKBACK), end)
                job_id = start_analysis(api, records)
                print(f"Sent {len(records)} live records ({count} errors). Analysis started: {job_id}", flush=True)
                print(f"Follow it at {api}/app/#/incidents", flush=True)
                if once:
                    return
                sleep(cooldown)
                earliest = now()  # one failure starts one analysis
            last_problem = ""
        except (CollectionInputError, OSError, ValueError, KeyError) as problem:
            # A half-written line, a log that does not exist yet, or RootTrace being down: try again.
            if str(problem) != last_problem:
                last_problem = str(problem)
                print(f"Waiting: {last_problem}", file=sys.stderr, flush=True)
        sleep(poll)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs", type=Path, nargs="+", required=True, help="service log files to follow")
    parser.add_argument("--api", default="http://localhost:8000", help="RootTrace address")
    parser.add_argument("--errors", type=int, default=3, help="errors within 60s that start an analysis")
    parser.add_argument("--settle", type=float, default=10, help="seconds to keep collecting after the errors appear")
    parser.add_argument("--cooldown", type=float, default=300, help="seconds before another analysis may start")
    args = parser.parse_args()
    if args.errors < 1 or args.settle < 0 or args.cooldown < 0 or not args.api.startswith(("http://", "https://")):
        parser.error("--errors must be at least 1, times cannot be negative, and --api must be an http(s) address")
    try:
        watch(args.logs, args.api.rstrip("/"), errors=args.errors, settle=args.settle, cooldown=args.cooldown)
    except KeyboardInterrupt:
        print("Stopped watching.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
