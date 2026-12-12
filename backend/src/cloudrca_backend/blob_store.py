"""Object storage for uploaded log files and finished RCA reports (Amazon S3 on AWS)."""

from __future__ import annotations

import importlib
import os
from typing import Any, Protocol


class BlobStore(Protocol):
    def put(self, key: str, content: bytes, content_type: str) -> None: ...

    def get(self, key: str) -> bytes: ...


class S3BlobStore:
    """Keeps large, write-once files out of the database; objects are encrypted by the bucket's default encryption."""

    def __init__(self, bucket: str, client: Any | None = None) -> None:
        if client is None:
            region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION")
            client = importlib.import_module("boto3").client("s3", region_name=region)  # boto3 comes with the "aws" extra
        self.bucket = bucket
        self.client = client

    def put(self, key: str, content: bytes, content_type: str) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=content, ContentType=content_type)

    def get(self, key: str) -> bytes:
        return bytes(self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read())


def blob_store_from_env() -> BlobStore | None:
    """S3 when CLOUDRCA_BLOB_BUCKET is set; otherwise files stay in the database (laptop and tests)."""
    bucket = os.getenv("CLOUDRCA_BLOB_BUCKET", "").strip()
    return S3BlobStore(bucket) if bucket else None
