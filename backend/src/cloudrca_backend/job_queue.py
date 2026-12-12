"""Job queue used when the API and the RCA worker run as separate services (Amazon SQS on AWS)."""

from __future__ import annotations

import importlib
import json
import os
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class QueuedJob:
    job_id: str
    receipt: str
    receive_count: int


class JobQueue(Protocol):
    def send(self, job_id: str) -> None: ...

    def receive(self, wait_seconds: int) -> tuple[QueuedJob, ...]: ...

    def delete(self, receipt: str) -> None: ...

    def release(self, receipt: str) -> None:
        """Make a received job visible again right away, for another worker."""
        ...

    def ready(self) -> bool: ...


class SqsJobQueue:
    """One SQS message per analysis job; the body carries only the job ID, never dataset content."""

    def __init__(self, queue_url: str, client: Any | None = None) -> None:
        if client is None:
            region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")  # boto3 itself only reads the second
            client = importlib.import_module("boto3").client("sqs", region_name=region)  # boto3 comes with the "aws" extra
        self.queue_url = queue_url
        self.client = client

    def send(self, job_id: str) -> None:
        self.client.send_message(QueueUrl=self.queue_url, MessageBody=json.dumps({"job_id": job_id}))

    def receive(self, wait_seconds: int) -> tuple[QueuedJob, ...]:
        response = self.client.receive_message(
            QueueUrl=self.queue_url, MaxNumberOfMessages=1, WaitTimeSeconds=wait_seconds,
            MessageSystemAttributeNames=["ApproximateReceiveCount"],
        )
        jobs = []
        for message in response.get("Messages", []):
            try:
                job_id = str(json.loads(message["Body"])["job_id"])
            except (KeyError, TypeError, ValueError):
                job_id = ""  # malformed message: the worker deletes it without running anything
            count = int(message.get("Attributes", {}).get("ApproximateReceiveCount", "1"))
            jobs.append(QueuedJob(job_id=job_id, receipt=str(message["ReceiptHandle"]), receive_count=count))
        return tuple(jobs)

    def delete(self, receipt: str) -> None:
        self.client.delete_message(QueueUrl=self.queue_url, ReceiptHandle=receipt)

    def release(self, receipt: str) -> None:
        self.client.change_message_visibility(QueueUrl=self.queue_url, ReceiptHandle=receipt, VisibilityTimeout=0)

    def ready(self) -> bool:
        try:
            self.client.get_queue_attributes(QueueUrl=self.queue_url, AttributeNames=["QueueArn"])
        except Exception:
            return False
        return True
