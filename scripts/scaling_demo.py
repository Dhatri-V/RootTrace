"""One-command horizontal scaling demo: the same analysis jobs with one worker, then with automatic scaling.

The queue protocol, job store and worker loop are the real RootTrace code, and every worker is its own process.
Two parts are stand-ins, so the demo is free and offline: a SQLite file replaces Amazon SQS, and a fixed wait
replaces the AI analysis.
"""

from __future__ import annotations

import argparse
import math
import multiprocessing
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from multiprocessing.process import BaseProcess
from pathlib import Path
from typing import Any

import structlog
from cloudrca_backend.api import TERMINAL, AnalysisResult, ArtifactKind, JobRepository, JobStatus
from cloudrca_backend.job_queue import QueuedJob
from cloudrca_backend.worker import run_worker

# Keep in step with deployment/terraform: worker_max_tasks and target_value.
MAX_WORKERS = 3
TARGET_WAITING = 2


class LocalQueue:
    """A JobQueue in a SQLite file, so separate worker processes can share it."""

    def __init__(self, path: Path) -> None:
        self.path = path
        with self._connect() as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS jobs (id INTEGER PRIMARY KEY, job_id TEXT, received INTEGER DEFAULT 0)")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            yield connection
        finally:
            connection.close()

    def send(self, job_id: str) -> None:
        with self._connect() as connection:
            connection.execute("INSERT INTO jobs (job_id) VALUES (?)", (job_id,))

    def receive(self, wait_seconds: int) -> tuple[QueuedJob, ...]:
        deadline = time.monotonic() + wait_seconds
        while True:
            with self._connect() as connection:
                row = connection.execute(
                    "UPDATE jobs SET received = 1 WHERE id = (SELECT min(id) FROM jobs WHERE received = 0) RETURNING id, job_id"
                ).fetchone()
            if row:
                return (QueuedJob(job_id=row[1], receipt=str(row[0]), receive_count=1),)
            if time.monotonic() >= deadline:
                return ()
            time.sleep(0.05)

    def delete(self, receipt: str) -> None:
        with self._connect() as connection:
            connection.execute("DELETE FROM jobs WHERE id = ?", (receipt,))

    def release(self, receipt: str) -> None:
        with self._connect() as connection:
            connection.execute("UPDATE jobs SET received = 0 WHERE id = ?", (receipt,))

    def ready(self) -> bool:
        return True

    def waiting(self) -> int:
        with self._connect() as connection:
            return int(connection.execute("SELECT count(*) FROM jobs WHERE received = 0").fetchone()[0])


@dataclass(frozen=True)
class Run:
    seconds: float
    jobs_by_worker: dict[str, int]


def desired_workers(current: int, waiting: int, maximum: int) -> int:
    """Scale out in proportion to the waiting jobs, like the target tracking rule on AWS. Never scales in."""
    return max(current, min(maximum, math.ceil(current * waiting / TARGET_WAITING)))


def _worker(folder: Path, name: str, job_seconds: float, stop: Any) -> None:
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(50))

    def analyse(_payload: dict[str, object]) -> AnalysisResult:
        time.sleep(job_seconds)  # stands in for waiting on the AI models
        return AnalysisResult(artifacts=((ArtifactKind.RUN, {"worker": name}),))

    run_worker(JobRepository(folder / "jobs.sqlite3"), analyse, LocalQueue(folder / "queue.sqlite3"), stop.is_set, wait_seconds=1)


def run(jobs: int, maximum: int, job_seconds: float, folder: Path) -> Run:
    repository, queue = JobRepository(folder / "jobs.sqlite3"), LocalQueue(folder / "queue.sqlite3")
    context = multiprocessing.get_context("spawn")
    stop = context.Event()
    workers: list[BaseProcess] = []

    def add_worker() -> None:
        name = f"worker-{len(workers) + 1}"
        workers.append(context.Process(target=_worker, args=(folder, name, job_seconds, stop), daemon=True))
        workers[-1].start()

    job_ids = [repository.create({"demo": number}).job_id for number in range(jobs)]
    limit = time.monotonic() + 60 + jobs * job_seconds
    previous = ""
    started = time.monotonic()
    try:
        add_worker()
        for job_id in job_ids:
            queue.send(job_id)
        while True:
            finished = [job for job in map(repository.get, job_ids) if job is not None and job.status in TERMINAL]
            waiting = queue.waiting()
            for _ in range(desired_workers(len(workers), waiting, maximum) - len(workers)):
                add_worker()
            line = f"  workers {'#' * len(workers):<{MAX_WORKERS}}  waiting {waiting:>2}  done {len(finished):>2}/{jobs}"
            if line != previous:
                print(f"{time.monotonic() - started:5.1f}s{line}", flush=True)
                previous = line
            if len(finished) == jobs:
                break
            if time.monotonic() > limit or not any(worker.is_alive() for worker in workers):
                raise RuntimeError("the workers stopped before finishing every job")
            time.sleep(0.1)
        seconds = time.monotonic() - started
    finally:
        stop.set()
        for worker in workers:
            worker.join(timeout=job_seconds + 10)
            if worker.is_alive():
                worker.terminate()
    if any(job.status is not JobStatus.COMPLETED for job in finished):
        raise RuntimeError("some jobs failed")
    done_by = [str(item.payload["worker"]) for job_id in job_ids for item in repository.artifacts(job_id)]
    if len(done_by) != jobs:
        raise RuntimeError(f"{jobs} jobs produced {len(done_by)} results")
    return Run(seconds, dict(sorted(Counter(done_by).items())))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--jobs", type=int, default=12, help="incidents to analyse (default: 12)")
    parser.add_argument("--job-seconds", type=float, default=2.0, help="simulated AI time per incident (default: 2)")
    args = parser.parse_args()
    if not 1 <= args.jobs <= 200 or not 0 <= args.job_seconds <= 60:
        parser.error("--jobs must be 1 to 200 and --job-seconds 0 to 60")
    print(f"{args.jobs} incidents arrive at once. Real queue workers; the AI time is simulated ({args.job_seconds:g}s each).")
    results = []
    for title, maximum in (("One worker", 1), (f"Automatic scaling, up to {MAX_WORKERS} workers", MAX_WORKERS)):
        print(f"\n{title}")
        with tempfile.TemporaryDirectory() as folder:
            results.append(run(args.jobs, maximum, args.job_seconds, Path(folder)))
    one, scaled = results
    print(f"\nOne worker:        {one.seconds:5.1f}s")
    print(f"Automatic scaling: {scaled.seconds:5.1f}s  ({one.seconds / scaled.seconds:.1f}x faster)")
    print("Shared work:       " + ", ".join(f"{name} did {count}" for name, count in scaled.jobs_by_worker.items()))
    print(f"Every incident was analysed exactly once ({args.jobs} of {args.jobs}).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
