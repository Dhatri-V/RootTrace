"""Send new lab log records to RootTrace every few seconds (standard library only)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.collect_jsonl import CollectionInputError, Record  # noqa: E402
from scripts.watch_live import collect_window  # noqa: E402

BATCH_RECORDS = 200


def post_records(api: str, key: str, records: Sequence[Record]) -> dict[str, object]:
    request = urllib.request.Request(
        f"{api}/api/v1/logs", data=json.dumps({"records": list(records)}).encode(),
        headers={"Content-Type": "application/json", "X-API-Key": key}, method="POST",
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if not isinstance(payload, dict):
        raise ValueError("RootTrace returned an unexpected response")
    return payload


def send(
    logs: Sequence[Path],
    api: str,
    key: str,
    *,
    every: float,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> None:
    """Send each finished time slice once; after a failure, send that slice again."""
    start = now().replace(microsecond=0)
    print(f"Sending {len(logs)} live logs to {api}.", flush=True)
    while True:
        sleep(every)
        end = now().replace(microsecond=0)
        try:
            # collect_window includes its last second, so stop one second early to keep the slices apart.
            records = collect_window(logs, start, end - timedelta(seconds=1))[0] if end > start else []
            for index in range(0, len(records), BATCH_RECORDS):
                receipt = post_records(api, key, records[index : index + BATCH_RECORDS])
                if receipt.get("analysis_job_id"):
                    print(f"Errors are rising. Analysis started: {receipt['analysis_job_id']}", flush=True)
            start = end
        except urllib.error.HTTPError as problem:
            if problem.code == 401:
                raise SystemExit("RootTrace refused the key. Check ROOTTRACE_API_KEY and CLOUDRCA_INGEST_KEYS.") from None
            print(f"Waiting: RootTrace answered {problem.code}", file=sys.stderr, flush=True)
        except (CollectionInputError, OSError, ValueError) as problem:
            print(f"Waiting: {problem}", file=sys.stderr, flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--logs", type=Path, nargs="+", required=True, help="service log files to follow")
    parser.add_argument("--api", default="http://localhost:8000", help="RootTrace address")
    parser.add_argument("--every", type=float, default=5, help="seconds between batches")
    args = parser.parse_args()
    key = os.environ.get("ROOTTRACE_API_KEY", "")
    if not key:
        print("Set ROOTTRACE_API_KEY first.", file=sys.stderr)
        return 1
    if args.every < 1:
        parser.error("--every must be at least 1")
    try:
        send(args.logs, args.api.rstrip("/"), key, every=args.every)
    except KeyboardInterrupt:
        print("\nStopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
