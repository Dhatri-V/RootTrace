"""RCA worker service: pulls analysis jobs from the queue and runs the pipeline outside the API."""

from __future__ import annotations

import os
import signal
from collections.abc import Callable
from types import FrameType

import structlog

from .api import AnalysisRunner, JobRepository, JobStatus, execute_job
from .blob_store import blob_store_from_env
from .job_queue import JobQueue, QueuedJob, SqsJobQueue

logger = structlog.get_logger(__name__)
INTERRUPTED = "worker stopped before the analysis finished; retry the job"


def process(job: QueuedJob, repository: JobRepository, runner: AnalysisRunner, queue: JobQueue) -> None:
    """Run one queued job, then remove its message. A redelivered message for a job left running means its worker died."""
    if job.job_id:
        current = repository.get(job.job_id)
        if current is not None and current.status is JobStatus.RUNNING and job.receive_count > 1:
            repository.transition(job.job_id, JobStatus.FAILED, INTERRUPTED)
            logger.warning("analysis_job_interrupted", job_id=job.job_id)
        else:
            execute_job(repository, runner, job.job_id)
    queue.delete(job.receipt)


def run_worker(
    repository: JobRepository, runner: AnalysisRunner, queue: JobQueue, should_stop: Callable[[], bool], wait_seconds: int = 20
) -> None:
    while not should_stop():
        for job in queue.receive(wait_seconds):
            if should_stop():
                # Stop arrived during the long poll: hand the job straight back instead of
                # leaving it invisible until the visibility timeout expires.
                queue.release(job.receipt)
                logger.info("analysis_job_released", job_id=job.job_id)
                continue
            process(job, repository, runner, queue)


def main() -> None:
    from .pipeline import build_production_pipeline

    queue_url = os.getenv("CLOUDRCA_JOB_QUEUE_URL", "").strip()
    if not queue_url:
        raise SystemExit("CLOUDRCA_JOB_QUEUE_URL is required for the worker")
    database = os.getenv("CLOUDRCA_DATABASE_URL", "") or os.getenv("CLOUDRCA_API_DATABASE", "data/cloudrca.sqlite3")
    repository = JobRepository(database, blob_store_from_env())
    runner = build_production_pipeline(repository.dataset_content, deployment_lookup=repository.latest_deployment)
    stopping = False

    def stop(_signal: int, _frame: FrameType | None) -> None:
        nonlocal stopping
        stopping = True  # finish the current job, then exit (ECS sends SIGTERM before stopping a task)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    logger.info("worker_started")
    run_worker(repository, runner, SqsJobQueue(queue_url), lambda: stopping)
    logger.info("worker_stopped")
