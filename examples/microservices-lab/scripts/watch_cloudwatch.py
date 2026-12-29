"""Start one RootTrace analysis for each CloudWatch alarm about the shop on AWS (needs only the AWS CLI)."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.collect_jsonl import CollectionInputError, Record  # noqa: E402
from scripts.watch_live import collect_window, start_analysis  # noqa: E402

ALARM = "roottrace-shop-orders-failing"
LOG_GROUP = "/roottrace-shop"
CONTEXT = timedelta(minutes=5)  # what happened just before the alarm helps explain it
METRIC_CONTEXT = timedelta(minutes=15)  # AWS measures the server's CPU only every five minutes
METRICS = {"cpu": ("AWS/EC2", "CPUUtilization", 300), "memory": ("RootTraceShop", "mem_used_percent", 60)}
Aws = Callable[..., dict[str, Any]]


class AwsError(RuntimeError):
    """The AWS CLI refused or failed."""


def aws_cli(region: str) -> Aws:
    def call(*args: str) -> dict[str, Any]:
        command = ["aws", *args, "--region", region, "--output", "json"]
        result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=60)
        if result.returncode:
            raise AwsError(result.stderr.strip() or f"aws {args[0]} failed")
        payload: dict[str, Any] = json.loads(result.stdout)
        return payload

    return call


def firing_since(aws: Aws) -> datetime | None:
    """Return when the alarm started, or None while orders are fine."""
    alarms = aws("cloudwatch", "describe-alarms", "--alarm-names", ALARM)["MetricAlarms"]
    if not alarms:
        raise AwsError(f"the alarm {ALARM} does not exist in this region")
    if alarms[0]["StateValue"] != "ALARM":
        return None
    return datetime.fromisoformat(alarms[0]["StateTransitionedTimestamp"]).astimezone(UTC)


def _json_object(text: str) -> bool:
    try:
        return isinstance(json.loads(text), dict)
    except ValueError:
        return False


def read_logs(aws: Aws, instance_id: str, start: datetime, end: datetime) -> list[Record]:
    """Return the shop's logs from that window as RootTrace records."""
    events = aws(
        "logs", "filter-log-events", "--log-group-name", LOG_GROUP,
        "--start-time", str(int(start.timestamp() * 1000)), "--end-time", str(int(end.timestamp() * 1000)),
    )["events"]
    streams: dict[str, list[str]] = defaultdict(list)
    for event in events:
        if _json_object(event["message"]):
            streams[Path(event["logStreamName"]).name].append(event["message"].strip())
    with tempfile.TemporaryDirectory() as folder:
        paths = []
        for name, lines in sorted(streams.items()):
            paths.append(Path(folder) / f"{name}.jsonl")
            paths[-1].write_text("\n".join(lines) + "\n", encoding="utf-8")
        records = collect_window(paths, start, end)[0]
    for record in records:
        record.update(source="aws.cloudwatch.logs", log_group=LOG_GROUP, instance_id=instance_id)
    return records


def read_metrics(aws: Aws, instance_id: str, start: datetime, end: datetime) -> list[Record]:
    """Return the server's CPU and memory, so RootTrace can tell a server problem from a shop problem."""
    queries = [
        {"Id": key, "MetricStat": {
            "Metric": {"Namespace": namespace, "MetricName": name, "Dimensions": [{"Name": "InstanceId", "Value": instance_id}]},
            "Period": period, "Stat": "Average"}}
        for key, (namespace, name, period) in METRICS.items()
    ]
    results = aws(
        "cloudwatch", "get-metric-data", "--metric-data-queries", json.dumps(queries),
        "--start-time", start.isoformat(), "--end-time", end.isoformat(),
    )["MetricDataResults"]
    records: list[Record] = []
    for result in results:
        namespace, name, period = METRICS[result["Id"]]
        for moment, value in zip(result["Timestamps"], result["Values"], strict=True):
            timestamp = datetime.fromisoformat(moment).astimezone(UTC).isoformat().replace("+00:00", "Z")
            records.append({
                "cloudrca_record": "aws.cloudwatch.metric", "timestamp": timestamp, "source": "aws.cloudwatch.metrics",
                "event_id": f"{instance_id}-{name}-{timestamp}", "namespace": namespace, "metric_name": name,
                "value": value, "statistic": "Average", "period_seconds": period, "unit": "Percent",
                "dimensions": {"InstanceId": instance_id},
            })
    return records


def fetch_code() -> None:
    """RootTrace shows a commit's changed lines only if this computer has the commit. Without it the analysis still runs."""
    try:
        subprocess.run(["git", "fetch", "--quiet", "origin"], cwd=Path(__file__).parent, check=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as problem:
        print(f"Changed lines may be missing: {problem}", file=sys.stderr, flush=True)


def watch(
    aws: Aws,
    api: str,
    instance_id: str,
    *,
    poll: float = 10,
    settle: float = 15,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    prepare: Callable[[], None] = lambda: None,
) -> None:
    handled: datetime | None = None
    last_problem = ""
    print("Watching the shop on AWS. An analysis starts when its alarm fires.", flush=True)
    while True:
        try:
            since = firing_since(aws)
            if since is not None and since != handled:
                print(f"Orders are failing on AWS since {since:%H:%M:%S} UTC. Collecting the evidence...", flush=True)
                sleep(settle)  # the newest log lines need a few seconds to reach CloudWatch
                end = now()
                records = read_logs(aws, instance_id, since - CONTEXT, end)
                records += read_metrics(aws, instance_id, since - METRIC_CONTEXT, end)
                prepare()
                # The alarm's start time is the key: a retry or a restarted watcher gets the same job back.
                job_id = start_analysis(api, records, key=f"{ALARM}-{since.isoformat()}")
                handled = since
                print(f"Sent {len(records)} records. Analysis: {job_id}\nFollow it at {api}/app/#/incidents", flush=True)
            last_problem = ""
        except (AwsError, CollectionInputError, OSError, subprocess.TimeoutExpired, ValueError, KeyError) as problem:
            if str(problem) != last_problem:
                last_problem = str(problem)
                print(f"Waiting: {last_problem}", file=sys.stderr, flush=True)
        sleep(poll)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--region", required=True)
    parser.add_argument("--instance-id", required=True, help="the shop's server")
    parser.add_argument("--api", default="http://localhost:8000", help="RootTrace address")
    args = parser.parse_args()
    if not args.api.startswith(("http://", "https://")):
        parser.error("--api must be an http(s) address")
    try:
        watch(aws_cli(args.region), args.api.rstrip("/"), args.instance_id, prepare=fetch_code)
    except KeyboardInterrupt:
        print("Stopped watching.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
