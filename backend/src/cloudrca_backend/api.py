"""Versioned FastAPI API with durable analysis jobs and artifacts (SQLite locally, PostgreSQL on AWS)."""

from __future__ import annotations

import enum
import hashlib
import json
import os
import re
import secrets
import shutil
import time
import urllib.parse
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

import structlog
import uvicorn
from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import (
    Column,
    Engine,
    ForeignKey,
    Integer,
    LargeBinary,
    MetaData,
    Row,
    Table,
    Text,
    create_engine,
    event,
    func,
    insert,
    inspect,
    select,
    update,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.pool import NullPool
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import RequestResponseEndpoint
from starlette.middleware.cors import CORSMiddleware
from starlette.middleware.sessions import SessionMiddleware

from .auth import (
    AuthRepository,
    Principal,
    Role,
    authorize,
    github_authorize_url,
    github_profile,
    session_max_age,
    validate_production_config,
)
from .auth import members as auth_members
from .auth import users as auth_users
from .blob_store import BlobStore, blob_store_from_env
from .job_queue import JobQueue
from .live_intake import MAX_BATCH_BYTES, MAX_BATCH_RECORDS, LiveIntake, app_for_key, load_intake_keys, utc_now
from .rollback import RollbackController
from .shop_rollback import RollbackError, Shop, carry_out, load_shop, plan
from .similar_incidents import compare, could_match

logger = structlog.get_logger(__name__)
SCHEMA_VERSION = 4
SIMILAR_CANDIDATES, SIMILAR_LIMIT = 50, 3


class JobStatus(str, enum.Enum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ArtifactKind(str, enum.Enum):
    RUN = "run"
    EVENT = "event"
    FINDING = "finding"
    INCIDENT = "incident"
    GRAPH = "graph"
    REPORT = "report"
    UPLOAD = "upload"


TERMINAL = {JobStatus.COMPLETED, JobStatus.PARTIAL, JobStatus.FAILED, JobStatus.CANCELLED}
TRANSITIONS = {JobStatus.QUEUED: {JobStatus.RUNNING, JobStatus.CANCELLED}, JobStatus.RUNNING: TERMINAL}


class CreateJob(BaseModel):
    model_config = ConfigDict(extra="forbid")
    payload: dict[str, object] = Field(default_factory=dict)


class Job(BaseModel):
    job_id: str
    status: JobStatus
    created_at: datetime
    updated_at: datetime
    payload: dict[str, object]
    error: str | None = None


class Artifact(BaseModel):
    artifact_id: str
    job_id: str
    kind: ArtifactKind
    payload: dict[str, object]


class LogBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    records: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_BATCH_RECORDS)


class LogReceipt(BaseModel):
    accepted: int
    duplicates: int
    rejected: int
    analysis_job_id: str | None = None


class Upload(BaseModel):
    upload_id: str
    job_id: str
    filename: str
    content_type: str
    size: int
    sha256: str


class Dataset(BaseModel):
    dataset_id: str
    filename: str
    sha256: str
    validation: dict[str, object]


class SimilarIncident(BaseModel):
    artifact_id: str
    summary: str
    timestamp: str
    score: float
    layers: tuple[str, ...]
    components: tuple[str, ...]
    signals: tuple[str, ...]


class Page(BaseModel):
    items: list[Artifact]
    total: int
    offset: int
    limit: int


class ReviewDecisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target: str = Field(min_length=1, max_length=500)
    decision: Literal["accepted", "rejected", "approved"]


class ReviewDecision(BaseModel):
    id: str
    incident_id: str
    target: str
    reviewer_name: str
    reviewer_id: str
    decision: str
    timestamp: datetime


class TargetReviews(BaseModel):
    latest: ReviewDecision | None = None
    history: list[ReviewDecision]


class RollbackApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1, max_length=50)


class Rollback(BaseModel):
    """``state`` is off, unavailable, ready, unsafe, running, unknown, blocked, recovered or not_recovered."""

    state: str
    approved_by: str | None = None
    approved_at: datetime | None = None
    detail: dict[str, object] = Field(default_factory=dict)


class IncidentReviews(BaseModel):
    incident_id: str
    targets: dict[str, TargetReviews]


@dataclass(frozen=True)
class AnalysisResult:
    status: JobStatus = JobStatus.COMPLETED
    artifacts: tuple[tuple[ArtifactKind, dict[str, object]], ...] = ()
    error: str | None = None


AnalysisRunner = Callable[[dict[str, object]], AnalysisResult]
CapabilityProbe = Callable[[], bool]


def default_runner(payload: dict[str, object]) -> AnalysisResult:
    """Record a run boundary; production analysis is injected by the application host."""
    return AnalysisResult(artifacts=((ArtifactKind.RUN, {"status": "completed"}),))


metadata = MetaData()
schema_versions = Table("schema_version", metadata, Column("version", Integer, primary_key=True, autoincrement=False))
jobs_table = Table(
    "analysis_jobs",
    metadata,
    Column("job_id", Text, primary_key=True),
    Column("status", Text, nullable=False),
    Column("created_at", Text, nullable=False),
    Column("updated_at", Text, nullable=False),
    Column("payload", Text, nullable=False),
    Column("error", Text),
    Column("owner_id", Text),
)
artifacts_table = Table(
    "analysis_artifacts",
    metadata,
    Column("artifact_id", Text, primary_key=True),
    Column("job_id", Text, ForeignKey("analysis_jobs.job_id"), nullable=False),
    Column("kind", Text, nullable=False),
    Column("payload", Text, nullable=False),
)
uploads_table = Table(
    "analysis_uploads",
    metadata,
    Column("upload_id", Text, primary_key=True),
    Column("job_id", Text, ForeignKey("analysis_jobs.job_id"), nullable=False),
    Column("filename", Text, nullable=False),
    Column("content_type", Text, nullable=False),
    Column("content", LargeBinary, nullable=False),
    Column("sha256", Text, nullable=False),
)
datasets_table = Table(
    "datasets",
    metadata,
    Column("dataset_id", Text, primary_key=True),
    Column("idempotency_key", Text, unique=True),
    Column("filename", Text, nullable=False),
    Column("content", LargeBinary, nullable=False),
    Column("sha256", Text, nullable=False),
    Column("validation", Text, nullable=False),
    Column("owner_id", Text),
)
requests_table = Table(
    "analysis_requests",
    metadata,
    Column("idempotency_key", Text, primary_key=True),
    Column("dataset_id", Text, nullable=False),
    Column("job_id", Text, nullable=False),
)
incident_reviews_table = Table(
    "incident_reviews",
    metadata,
    Column("id", Text, primary_key=True),
    Column("incident_id", Text, nullable=False),
    Column("target", Text, nullable=False),
    Column("reviewer_name", Text, nullable=False),
    Column("reviewer_id", Text),
    Column("decision", Text, nullable=False),
    Column("created_at", Text, nullable=False),
)

ROLLBACK_LIMIT = timedelta(minutes=10)  # longer than an attempt should take; after this the result is unknown until it is saved
rollbacks_table = Table(
    "incident_rollbacks", metadata,
    Column("incident_key", Text, primary_key=True),  # one attempt per incident, enforced by the database
    Column("state", Text, nullable=False), Column("approved_by", Text, nullable=False),
    Column("approved_at", Text, nullable=False), Column("detail", Text, nullable=False),
)


def database_engine(database: Path | str) -> Engine:
    """SQLite for a local file path; any SQLAlchemy URL (e.g. ``postgresql+psycopg://...``) otherwise."""
    if isinstance(database, str) and "://" in database:
        return create_engine(database, pool_pre_ping=True)
    path = Path(database)
    path.parent.mkdir(parents=True, exist_ok=True)
    engine = create_engine(f"sqlite:///{path}", poolclass=NullPool)

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection: Any, _record: object) -> None:
        dbapi_connection.execute("PRAGMA foreign_keys = ON")

    return engine


def _artifact(row: Row[Any]) -> Artifact:
    return Artifact(
        artifact_id=str(row.artifact_id),
        job_id=str(row.job_id),
        kind=ArtifactKind(str(row.kind)),
        payload=json.loads(str(row.payload)),
    )


def _dataset(row: Row[Any]) -> Dataset:
    return Dataset(
        dataset_id=str(row.dataset_id),
        filename=str(row.filename),
        sha256=str(row.sha256),
        validation=json.loads(str(row.validation)),
    )


def artifact_event_ids(payload: Mapping[str, object]) -> set[str]:
    values = payload.get("event_ids")
    return {item for item in values if isinstance(item, str)} if isinstance(values, list) else set()


class JobRepository:
    def __init__(self, database: Path | str, blobs: BlobStore | None = None) -> None:
        """With ``blobs`` set (S3 on AWS), dataset files live in object storage and finished reports are archived there."""
        self.database = database
        self.engine = database_engine(database)
        self.blobs = blobs
        self.migrate()

    def migrate(self) -> None:
        metadata.create_all(self.engine)
        with self.engine.begin() as connection:
            for table_name in ("analysis_jobs", "datasets"):
                columns = {column["name"] for column in inspect(connection).get_columns(table_name)}
                if "owner_id" not in columns:
                    connection.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN owner_id TEXT")
            review_columns = {column["name"] for column in inspect(connection).get_columns("incident_reviews")}
            if "reviewer_id" not in review_columns:
                connection.exec_driver_sql("ALTER TABLE incident_reviews ADD COLUMN reviewer_id TEXT")
            if (
                connection.execute(
                    select(schema_versions.c.version).where(schema_versions.c.version == SCHEMA_VERSION)
                ).first()
                is None
            ):
                connection.execute(insert(schema_versions).values(version=SCHEMA_VERSION))

    @staticmethod
    def _review(row: Row[Any]) -> ReviewDecision:
        return ReviewDecision(
            id=str(row.id),
            incident_id=str(row.incident_id),
            target=str(row.target),
            reviewer_name=str(row.reviewer_name),
            reviewer_id=str(row.reviewer_id or "legacy-unverified"),
            decision=str(row.decision),
            timestamp=datetime.fromisoformat(str(row.created_at)),
        )

    def save_review(self, incident_id: str, target: str, reviewer: Principal, decision: str) -> ReviewDecision:
        incident = self.artifact(ArtifactKind.INCIDENT, incident_id)
        if incident is None:
            raise KeyError("incident not found")
        valid_target = (
            target == "root"
            or re.fullmatch(r"alt-(0|[1-9][0-9]*)", target)
            or re.fullmatch(r"fix-[0-9a-f]{8}-[0-9a-f]{8}-[0-9]+", target)
        )
        if (
            not target
            or len(target) > 500
            or target.strip() != target
            or any(char in target for char in "\r\n")
            or not valid_target
        ):
            raise ValueError("invalid review target")
        reports = [
            item
            for item in self.artifacts(incident.job_id)
            if item.kind is ArtifactKind.REPORT
            and item.payload.get("incident_id") == incident.payload.get("incident_id")
        ]
        if not reports:
            raise ValueError("incident report not found")
        report = reports[0].payload
        if target == "root":
            pass
        elif target.startswith("alt-"):
            index = int(target.removeprefix("alt-"))
            alternatives = report.get("alternative_hypotheses")
            if not isinstance(alternatives, list) or index >= len(alternatives):
                raise ValueError("review target not found")
        else:
            remediations = report.get("remediations")
            if not isinstance(remediations, list):
                raise ValueError("review target not found")
            occurrences: dict[str, int] = {}
            valid_fix_targets: set[str] = set()
            for remediation in remediations:
                if not isinstance(remediation, dict):
                    continue

                def signature_value(value: object) -> object:
                    return "" if value is None else value

                signature = json.dumps(
                    [
                        signature_value(remediation.get("kind")),
                        signature_value(remediation.get("layer")),
                        signature_value(remediation.get("action")),
                        signature_value(remediation.get("rationale")),
                    ],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                occurrence = occurrences.get(signature, 0)
                occurrences[signature] = occurrence + 1
                hash_a = 0x811C9DC5
                hash_b = 0x9E3779B9
                units: list[int] = []
                for character in signature:
                    codepoint = ord(character)
                    if codepoint > 0xFFFF:
                        codepoint -= 0x10000
                        units.extend((0xD800 + (codepoint >> 10), 0xDC00 + (codepoint & 0x3FF)))
                    else:
                        units.append(codepoint)
                for index, unit in enumerate(units):
                    hash_a ^= unit
                    hash_a = (hash_a * 0x01000193) & 0xFFFFFFFF
                    hash_b ^= unit + index
                    hash_b = (hash_b * 0x85EBCA6B) & 0xFFFFFFFF
                valid_fix_targets.add(f"fix-{hash_a:08x}-{hash_b:08x}-{occurrence}")
            if target not in valid_fix_targets:
                raise ValueError("review target not found")
        if decision not in {"accepted", "rejected", "approved", "cleared"}:
            raise ValueError("invalid review decision")
        normalized = "accepted" if decision == "approved" else decision
        review_id = str(uuid4())
        timestamp = datetime.now(UTC).isoformat()
        with self.engine.begin() as connection:
            connection.execute(
                insert(incident_reviews_table).values(
                    id=review_id,
                    incident_id=incident_id,
                    target=target,
                    reviewer_name=reviewer.name or reviewer.login,
                    reviewer_id=reviewer.github_id,
                    decision=normalized,
                    created_at=timestamp,
                )
            )
        return ReviewDecision(
            id=review_id,
            incident_id=incident_id,
            target=target,
            reviewer_name=reviewer.name or reviewer.login,
            reviewer_id=reviewer.github_id,
            decision=normalized,
            timestamp=datetime.fromisoformat(timestamp),
        )

    def incident_reviews(self, incident_id: str) -> dict[str, TargetReviews]:
        if self.artifact(ArtifactKind.INCIDENT, incident_id) is None:
            raise KeyError("incident not found")
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(incident_reviews_table)
                .where(incident_reviews_table.c.incident_id == incident_id)
                .order_by(incident_reviews_table.c.created_at.desc(), incident_reviews_table.c.id.desc())
            ).all()
        history_by_target: dict[str, list[ReviewDecision]] = {}
        for row in rows:
            history_by_target.setdefault(str(row.target), []).append(self._review(row))
        targets: dict[str, TargetReviews] = {}
        for target, history in history_by_target.items():
            latest = history[0] if history and history[0].decision != "cleared" else None
            targets[target] = TargetReviews(latest=latest, history=history)
        return targets

    def rollback(self, key: str) -> Rollback | None:
        with self.engine.connect() as connection:
            row = connection.execute(select(rollbacks_table).where(rollbacks_table.c.incident_key == key)).first()
        if row is None:
            return None
        state, detail, approved_at = str(row.state), json.loads(str(row.detail)), datetime.fromisoformat(str(row.approved_at))
        if state == "running" and datetime.now(UTC) - approved_at > ROLLBACK_LIMIT:
            state, detail = "unknown", {"message": "The rollback is taking too long or was interrupted. Check the shop now."}
        return Rollback(state=state, approved_by=str(row.approved_by), approved_at=approved_at, detail=detail)

    def claim_rollback(self, key: str, approver: str) -> bool:
        """Record an approval; False when this incident already had its attempt. A blocked one changed nothing."""
        values = {"state": "running", "approved_by": approver, "approved_at": datetime.now(UTC).isoformat(), "detail": "{}"}
        with self.engine.begin() as connection:
            again = connection.execute(
                update(rollbacks_table)
                .where(rollbacks_table.c.incident_key == key, rollbacks_table.c.state == "blocked").values(**values)
            )
            if again.rowcount:
                return True
        try:
            with self.engine.begin() as connection:
                connection.execute(insert(rollbacks_table).values(incident_key=key, **values))
        except IntegrityError:
            return False
        return True

    def finish_rollback(self, key: str, state: str, detail: Mapping[str, object]) -> None:
        with self.engine.begin() as connection:
            connection.execute(
                update(rollbacks_table).where(rollbacks_table.c.incident_key == key).values(state=state, detail=json.dumps(detail))
            )

    def create(self, payload: dict[str, object], owner_id: str | None = None) -> Job:
        now, job_id = datetime.now(UTC), str(uuid4())
        with self.engine.begin() as connection:
            connection.execute(
                insert(jobs_table).values(
                    job_id=job_id,
                    status=JobStatus.QUEUED.value,
                    created_at=now.isoformat(),
                    updated_at=now.isoformat(),
                    payload=json.dumps(payload),
                    owner_id=owner_id,
                    error=None,
                )
            )
        return Job(job_id=job_id, status=JobStatus.QUEUED, created_at=now, updated_at=now, payload=payload)

    def get(self, job_id: str) -> Job | None:
        with self.engine.connect() as connection:
            row = connection.execute(select(jobs_table).where(jobs_table.c.job_id == job_id)).first()
        return self._job(row) if row else None

    def owns_job(self, job_id: str, owner_id: str) -> bool:
        with self.engine.connect() as connection:
            return (
                connection.execute(
                    select(jobs_table.c.job_id).where(jobs_table.c.job_id == job_id, jobs_table.c.owner_id == owner_id)
                ).first()
                is not None
            )

    def job_owner(self, job_id: str) -> str | None:
        with self.engine.connect() as connection:
            owner = connection.execute(
                select(jobs_table.c.owner_id).where(jobs_table.c.job_id == job_id)
            ).scalar_one_or_none()
        return str(owner) if owner is not None else None

    def transition(self, job_id: str, status: JobStatus, error: str | None = None) -> Job:
        current = self.get(job_id)
        if current is None:
            raise KeyError(job_id)
        if status not in TRANSITIONS.get(current.status, set()):
            raise ValueError(f"invalid transition {current.status.value} -> {status.value}")
        now = datetime.now(UTC)
        with self.engine.begin() as connection:
            connection.execute(
                update(jobs_table)
                .where(jobs_table.c.job_id == job_id)
                .values(status=status.value, updated_at=now.isoformat(), error=error)
            )
        logger.info("analysis_job_transitioned", job_id=job_id, status=status.value)
        return self.get(job_id) or current

    def save_artifact(self, job_id: str, kind: ArtifactKind, payload: dict[str, object]) -> Artifact:
        if self.get(job_id) is None:
            raise KeyError(job_id)
        artifact = Artifact(artifact_id=str(uuid4()), job_id=job_id, kind=kind, payload=payload)
        with self.engine.begin() as connection:
            connection.execute(
                insert(artifacts_table).values(
                    artifact_id=artifact.artifact_id, job_id=job_id, kind=kind.value, payload=json.dumps(payload)
                )
            )
        return artifact

    def save_artifacts(self, job_id: str, items: tuple[tuple[ArtifactKind, dict[str, object]], ...]) -> int:
        """Persist one job's generated artifacts in a single transaction, so a failure stores none of them."""
        if self.get(job_id) is None:
            raise KeyError(job_id)
        rows = [
            {"artifact_id": str(uuid4()), "job_id": job_id, "kind": kind.value, "payload": json.dumps(payload)}
            for kind, payload in items
        ]
        if rows:
            with self.engine.begin() as connection:
                connection.execute(insert(artifacts_table), rows)
            if self.blobs is not None:
                for row in rows:
                    if row["kind"] == ArtifactKind.REPORT.value:
                        key = f"reports/{job_id}/{row['artifact_id']}.json"
                        self.blobs.put(key, str(row["payload"]).encode(), "application/json")
        return len(rows)

    def artifacts(self, job_id: str) -> tuple[Artifact, ...]:
        with self.engine.connect() as connection:
            rows = connection.execute(
                select(artifacts_table)
                .where(artifacts_table.c.job_id == job_id)
                .order_by(artifacts_table.c.artifact_id)
            ).all()
        return tuple(_artifact(row) for row in rows)

    def query_artifacts(
        self, kind: ArtifactKind, offset: int, limit: int, owner_id: str | None = None
    ) -> tuple[tuple[Artifact, ...], int]:
        query = (
            select(artifacts_table)
            .join(jobs_table, artifacts_table.c.job_id == jobs_table.c.job_id)
            .where(artifacts_table.c.kind == kind.value)
        )
        if owner_id is not None:
            query = query.where(jobs_table.c.owner_id == owner_id)
        query = query.order_by(artifacts_table.c.artifact_id).offset(offset)
        if limit >= 0:  # a negative limit means "no limit", as in SQLite's LIMIT -1
            query = query.limit(limit)
        with self.engine.connect() as connection:
            total = int(
                connection.execute(
                    select(func.count())
                    .select_from(artifacts_table.join(jobs_table, artifacts_table.c.job_id == jobs_table.c.job_id))
                    .where(
                        artifacts_table.c.kind == kind.value,
                        *([jobs_table.c.owner_id == owner_id] if owner_id is not None else []),
                    )
                ).scalar_one()
            )
            rows = connection.execute(query).all()
        return tuple(_artifact(row) for row in rows), total

    def artifact(self, kind: ArtifactKind, artifact_id: str, owner_id: str | None = None) -> Artifact | None:
        query = (
            select(artifacts_table)
            .join(jobs_table, artifacts_table.c.job_id == jobs_table.c.job_id)
            .where(artifacts_table.c.kind == kind.value, artifacts_table.c.artifact_id == artifact_id)
        )
        if owner_id is not None:
            query = query.where(jobs_table.c.owner_id == owner_id)
        with self.engine.connect() as connection:
            row = connection.execute(query).first()
        return _artifact(row) if row else None

    def save_upload(self, job_id: str, filename: str, content_type: str, content: bytes) -> Upload:
        if self.get(job_id) is None:
            raise KeyError(job_id)
        if not filename or "\r" in filename or "\n" in filename:
            raise ValueError("invalid upload filename")
        upload = Upload(
            upload_id=str(uuid4()),
            job_id=job_id,
            filename=filename,
            content_type=content_type,
            size=len(content),
            sha256=hashlib.sha256(content).hexdigest(),
        )
        with self.engine.begin() as connection:
            connection.execute(
                insert(uploads_table).values(
                    upload_id=upload.upload_id,
                    job_id=job_id,
                    filename=filename,
                    content_type=content_type,
                    content=content,
                    sha256=upload.sha256,
                )
            )
        self.save_artifact(job_id, ArtifactKind.UPLOAD, upload.model_dump())
        return upload

    def upload_content(self, job_id: str, upload_id: str) -> tuple[Upload, bytes] | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(uploads_table).where(uploads_table.c.job_id == job_id, uploads_table.c.upload_id == upload_id)
            ).first()
        if row is None:
            return None
        content = bytes(row.content)
        return Upload(
            upload_id=str(row.upload_id),
            job_id=str(row.job_id),
            filename=str(row.filename),
            content_type=str(row.content_type),
            size=len(content),
            sha256=str(row.sha256),
        ), content

    def ready(self) -> bool:
        try:
            with self.engine.connect() as connection:
                return connection.execute(select(func.max(schema_versions.c.version))).scalar() == SCHEMA_VERSION
        except SQLAlchemyError:
            return False

    def create_dataset(
        self, filename: str, content: bytes, idempotency_key: str | None, owner_id: str | None = None
    ) -> Dataset:
        storage_key = f"{owner_id}:{idempotency_key}" if idempotency_key and owner_id else idempotency_key
        if idempotency_key:
            with self.engine.connect() as connection:
                row = connection.execute(
                    select(datasets_table).where(datasets_table.c.idempotency_key == storage_key)
                ).first()
            if row:
                return _dataset(row)
        validation = validate_dataset(filename, content)
        if not validation["valid"]:
            raise ValueError(str(validation["error"]))
        dataset = Dataset(
            dataset_id=str(uuid4()),
            filename=filename,
            sha256=hashlib.sha256(content).hexdigest(),
            validation=validation,
        )
        stored = content
        if self.blobs is not None:
            self.blobs.put(dataset_key(dataset.dataset_id), content, "application/octet-stream")
            stored = b""  # the database keeps only the metadata; the file is in object storage
        with self.engine.begin() as connection:
            connection.execute(
                insert(datasets_table).values(
                    dataset_id=dataset.dataset_id,
                    idempotency_key=storage_key,
                    filename=filename,
                    content=stored,
                    sha256=dataset.sha256,
                    validation=json.dumps(validation),
                    owner_id=owner_id,
                )
            )
        return dataset

    def dataset_content(self, dataset_id: str) -> tuple[str, bytes] | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(datasets_table.c.filename, datasets_table.c.content).where(
                    datasets_table.c.dataset_id == dataset_id
                )
            ).first()
        if row is None:
            return None
        content = bytes(row.content)
        if not content and self.blobs is not None:
            content = self.blobs.get(dataset_key(dataset_id))
        return str(row.filename), content

    def dataset(self, dataset_id: str, owner_id: str | None = None) -> Dataset | None:
        query = select(datasets_table).where(datasets_table.c.dataset_id == dataset_id)
        if owner_id is not None:
            query = query.where(datasets_table.c.owner_id == owner_id)
        with self.engine.connect() as connection:
            row = connection.execute(query).first()
        return _dataset(row) if row else None

    def analysis_request(self, dataset_id: str, idempotency_key: str | None, owner_id: str | None = None) -> Job:
        storage_key = f"{owner_id}:{idempotency_key}" if idempotency_key and owner_id else idempotency_key
        if idempotency_key:
            with self.engine.connect() as connection:
                row = connection.execute(
                    select(requests_table).where(requests_table.c.idempotency_key == storage_key)
                ).first()
            if row:
                if str(row.dataset_id) != dataset_id or self.dataset(dataset_id, owner_id) is None:
                    raise ValueError("idempotency key belongs to another dataset")
                return self.get(str(row.job_id)) or self.create({})
        if self.dataset(dataset_id, owner_id) is None:
            raise KeyError(dataset_id)
        job = self.create({"dataset_id": dataset_id, "stage": "queued"}, owner_id)
        if idempotency_key:
            with self.engine.begin() as connection:
                connection.execute(
                    insert(requests_table).values(idempotency_key=storage_key, dataset_id=dataset_id, job_id=job.job_id)
                )
        return job

    @staticmethod
    def _job(row: Row[Any]) -> Job:
        return Job(
            job_id=str(row.job_id),
            status=JobStatus(str(row.status)),
            created_at=datetime.fromisoformat(str(row.created_at)),
            updated_at=datetime.fromisoformat(str(row.updated_at)),
            payload=json.loads(str(row.payload)),
            error=str(row.error) if row.error is not None else None,
        )


def configured_jcode() -> bool:
    return shutil.which(os.getenv("CLOUDRCA_JCODE_BINARY", "jcode")) is not None


def configured_provider() -> bool:
    return bool(os.getenv(os.getenv("CLOUDRCA_GLM_API_KEY_ENV", "GEMINI_API_KEY")))


def dataset_key(dataset_id: str) -> str:
    return f"datasets/{dataset_id}"


def validate_dataset(filename: str, content: bytes) -> dict[str, object]:
    if len(content) > 10 * 1024 * 1024:
        return {"valid": False, "error": "dataset exceeds 10 MiB limit"}
    suffix = Path(filename).suffix.lower()
    if suffix not in {".json", ".jsonl"}:
        return {"valid": False, "error": "supported formats are .json and .jsonl"}
    try:
        if suffix == ".json":
            records = json.loads(content)
            count = len(records) if isinstance(records, list) else 1 if isinstance(records, dict) else 0
        else:
            records = [json.loads(line) for line in content.splitlines() if line.strip()]
            count = len(records)
        if not count or not all(isinstance(record, dict) for record in records if isinstance(records, list)):
            raise ValueError("records must be JSON objects")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        return {"valid": False, "error": f"invalid dataset: {error}"}
    return {"valid": True, "format": suffix.removeprefix("."), "record_count": count, "size_bytes": len(content)}


def execute_job(
    repository: JobRepository,
    runner: AnalysisRunner,
    job_id: str,
    on_complete: Callable[[str], None] | None = None,
) -> None:
    """Run one queued job to a terminal state. Used in-process locally and by the worker service on AWS."""
    try:
        job = repository.transition(job_id, JobStatus.RUNNING)
    except (KeyError, ValueError):
        return  # missing, or cancelled before it started
    try:
        result = runner(job.payload)
        current = repository.get(job_id)
        if current is None or current.status is not JobStatus.RUNNING:
            logger.info("analysis_job_result_discarded", job_id=job_id)
            return  # cancelled while running; do not attach results to a cancelled job
        repository.save_artifacts(job_id, result.artifacts)
        repository.transition(job_id, result.status, result.error)
        if result.status in {JobStatus.COMPLETED, JobStatus.PARTIAL} and on_complete is not None:
            try:
                on_complete(job_id)
            except Exception as exc:
                logger.error("automatic_rollback_check_failed", job_id=job_id, error_type=type(exc).__name__)
    except Exception as exc:
        # Only the exception type is logged: messages may contain provider output or dataset content.
        logger.error("analysis_job_failed", job_id=job_id, error_type=type(exc).__name__)
        try:
            repository.transition(job_id, JobStatus.FAILED, "analysis job failed")
        except Exception as transition_error:
            logger.error("analysis_job_state_not_recorded", job_id=job_id, error_type=type(transition_error).__name__)


WEB_DIR = Path(__file__).parent / "web"  # the browser console, served at /ui


def create_app(
    database: Path | str = Path("data/cloudrca.sqlite3"),
    runner: AnalysisRunner = default_runner,
    jcode_ready: CapabilityProbe = configured_jcode,
    provider_ready: CapabilityProbe = configured_provider,
    queue: JobQueue | None = None,
    blobs: BlobStore | None = None,
    ingest_keys: Mapping[str, str] | None = None,
    clock: Callable[[], datetime] = utc_now,
    shop: Shop | None = None,
) -> FastAPI:
    """With ``queue`` set, jobs go to the queue for the worker service instead of running inside the API."""
    repository = JobRepository(database, blobs)
    intake = LiveIntake(repository.engine)
    session_secret, secure_cookie = validate_production_config()

    def api_access(request: Request) -> None:
        if request.url.path.startswith("/api/v1/") and request.url.path != "/api/v1/logs":
            minimum = Role.VIEWER if request.method in {"GET", "HEAD", "OPTIONS"} else Role.ENGINEER
            authorize(request, minimum)

    app = FastAPI(title="CloudRCA API", version="1.0.0", dependencies=[Depends(api_access)])
    app.add_middleware(
        SessionMiddleware,
        secret_key=session_secret,
        session_cookie="roottrace_session",
        max_age=session_max_age(),
        same_site="lax",
        https_only=secure_cookie,
    )
    allowed_origins = [item.strip() for item in os.getenv("ROOTTRACE_ALLOWED_ORIGINS", "").split(",") if item.strip()]
    if allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=allowed_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["Content-Type", "X-CSRF-Token", "Idempotency-Key"],
        )
    app.state.auth_repository = AuthRepository(repository.engine)
    shop_dir = Path(__file__).resolve().parents[3] / "examples" / "microservices-lab"
    try:
        shop_port_offset = int(os.getenv("ROOTTRACE_SHOP_PORT_OFFSET", "0"))
    except ValueError:
        raise RuntimeError("ROOTTRACE_SHOP_PORT_OFFSET must be an integer") from None
    app.state.rollback_controller = RollbackController(repository.engine, shop_dir, shop_port_offset)

    def automatically_check_rollback(job_id: str) -> None:
        owner_id = repository.job_owner(job_id)
        if owner_id is None:
            return
        principal = app.state.auth_repository.principal(owner_id)
        if principal is None or principal.role < Role.ENGINEER:
            return
        for incident in repository.query_artifacts(ArtifactKind.INCIDENT, 0, -1, owner_id)[0]:
            if incident.job_id != job_id:
                continue
            event_ids = artifact_event_ids(incident.payload)
            evidence = [
                item.payload for item in repository.artifacts(job_id)
                if item.kind is ArtifactKind.EVENT and str(item.payload.get("event_id", "")) in event_ids
            ]
            if evidence:
                result = app.state.rollback_controller.execute(incident.artifact_id, owner_id, incident.payload, evidence)
                if result.get("status") != "recovered":
                    logger.warning(
                        "automatic_rollback_needs_engineer", incident_id=incident.artifact_id,
                        status=result.get("status"),
                    )

    app.state.automatic_rollback_check = automatically_check_rollback

    def oauth_redirect_uri() -> str:
        value = os.getenv("GITHUB_REDIRECT_URI", "http://127.0.0.1:8000/auth/github/callback")
        parsed = urllib.parse.urlparse(value)
        production = os.getenv("CLOUDRCA_PROFILE", "development") == "production"
        if (
            parsed.scheme not in ({"https"} if production else {"http", "https"})
            or not parsed.netloc
            or parsed.path != "/auth/github/callback"
            or parsed.query
            or parsed.fragment
        ):
            raise HTTPException(status_code=503, detail="GitHub OAuth callback configuration is invalid")
        return value

    @app.get("/auth/github")
    def github_sign_in(request: Request) -> RedirectResponse:
        if not os.getenv("GITHUB_CLIENT_ID") or not os.getenv("GITHUB_CLIENT_SECRET"):
            raise HTTPException(status_code=503, detail="GitHub OAuth is not configured")
        state = secrets.token_urlsafe(32)
        request.session.clear()
        request.session["oauth_state"] = state
        return RedirectResponse(github_authorize_url(state, oauth_redirect_uri()), status_code=302)

    @app.get("/auth/github/callback")
    def github_callback(
        request: Request, code: str | None = None, state: str | None = None, error: str | None = None
    ) -> RedirectResponse:
        expected = request.session.pop("oauth_state", None)
        if (
            error
            or not code
            or not state
            or not isinstance(expected, str)
            or not secrets.compare_digest(expected, state)
        ):
            request.session.clear()
            raise HTTPException(status_code=401, detail="GitHub sign-in was not completed")
        try:
            principal = app.state.auth_repository.upsert_identity(github_profile(code, oauth_redirect_uri()))
        except HTTPException:
            request.session.clear()
            raise
        except ValueError:
            request.session.clear()
            raise HTTPException(status_code=502, detail="GitHub authentication failed") from None
        session_id, session_token = app.state.auth_repository.issue_session(principal.github_id)
        request.session.clear()
        request.session.update(
            {
                "github_id": principal.github_id,
                "session_id": session_id,
                "session_token": session_token,
                "csrf_token": secrets.token_urlsafe(32),
            }
        )
        return RedirectResponse("/ui/", status_code=303)

    @app.get("/auth/me")
    def current_identity(request: Request) -> dict[str, object]:
        principal = authorize(request)
        return {
            "user": {
                "github_id": principal.github_id,
                "login": principal.login,
                "name": principal.name,
                "role": principal.role.name.lower(),
            },
            "csrf_token": request.session["csrf_token"],
        }

    @app.post("/auth/logout")
    def logout(request: Request) -> Response:
        authorize(request)
        expected, supplied = request.session.get("csrf_token"), request.headers.get("x-csrf-token")
        if not isinstance(expected, str) or not supplied or not secrets.compare_digest(expected, supplied):
            raise HTTPException(status_code=403, detail="CSRF validation failed")
        session_id = request.session.get("session_id")
        if isinstance(session_id, str):
            app.state.auth_repository.revoke_session(session_id)
        request.session.clear()
        return Response(status_code=204)

    @app.get("/api/v1/team/members")
    def team_members(request: Request) -> list[dict[str, str | None]]:
        authorize(request, Role.ADMIN)
        with repository.engine.connect() as connection:
            rows = connection.execute(
                select(auth_users, auth_members.c.role)
                .join(auth_members, auth_users.c.github_id == auth_members.c.github_id)
                .order_by(auth_users.c.login)
            ).all()
        return [
            {"github_id": str(row.github_id), "login": str(row.login), "name": row.name, "role": str(row.role)}
            for row in rows
        ]

    @app.put("/api/v1/team/members/{github_id}/role")
    def change_team_role(github_id: str, body: dict[str, str], request: Request) -> dict[str, str | None]:
        actor = authorize(request, Role.ADMIN)
        try:
            role = Role[body.get("role", "").upper()]
        except KeyError:
            raise HTTPException(status_code=422, detail="role must be viewer, engineer, or admin") from None
        if github_id == actor.github_id and role < Role.ADMIN:
            raise HTTPException(status_code=409, detail="admins cannot remove their own admin role")
        with repository.engine.begin() as connection:
            exists = connection.execute(
                select(auth_users.c.github_id).where(auth_users.c.github_id == github_id)
            ).first()
            if exists is None:
                raise HTTPException(status_code=404, detail="team member not found")
            current: str = connection.execute(
                select(auth_members.c.role).where(auth_members.c.github_id == github_id).with_for_update()
            ).scalar_one()
            if current == Role.ADMIN.name.lower() and role < Role.ADMIN:
                admins = connection.execute(
                    select(auth_members.c.github_id)
                    .where(auth_members.c.role == Role.ADMIN.name.lower())
                    .with_for_update()
                ).all()
                if len(admins) <= 1:
                    raise HTTPException(status_code=409, detail="the team must keep at least one admin")
            connection.execute(
                update(auth_members)
                .where(auth_members.c.github_id == github_id)
                .values(role=role.name.lower(), updated_by=actor.github_id, updated_at=datetime.now(UTC).isoformat())
            )
        member = app.state.auth_repository.principal(github_id)
        if member is None:
            raise HTTPException(status_code=404, detail="team member not found")
        return {
            "github_id": member.github_id,
            "login": member.login,
            "name": member.name,
            "role": member.role.name.lower(),
        }

    def dispatch(job_id: str, tasks: BackgroundTasks) -> None:
        if queue is None:
            tasks.add_task(execute_job, repository, runner, job_id, automatically_check_rollback)
            return
        try:
            queue.send(job_id)
        except Exception as exc:
            logger.error("analysis_job_not_queued", job_id=job_id, error_type=type(exc).__name__)
            repository.transition(job_id, JobStatus.CANCELLED, "could not queue the analysis job; retry it")
            raise HTTPException(status_code=503, detail="analysis queue unavailable") from None

    @app.get("/", include_in_schema=False)
    def home() -> RedirectResponse:
        return RedirectResponse("/ui/")

    @app.middleware("http")
    async def always_check_for_a_newer_console(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/ui"):
            # Without this, browsers keep showing an old console after an update.
            response.headers["Cache-Control"] = "no-cache"
        return response

    app.mount("/ui", StaticFiles(directory=WEB_DIR, html=True), name="ui")

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz")
    def readiness() -> dict[str, bool]:
        if queue is not None:  # the worker service owns JCode and the LLM provider
            database_ready, queue_ready = repository.ready(), queue.ready()
            return {"ready": database_ready and queue_ready, "database": database_ready, "queue": queue_ready}
        database_ready, jcode, provider = repository.ready(), jcode_ready(), provider_ready()
        return {
            "ready": database_ready and jcode and provider,
            "database": database_ready,
            "jcode": jcode,
            "provider": provider,
        }

    @app.post("/api/v1/analysis-jobs", status_code=202, response_model=Job)
    def create_job(request: CreateJob, tasks: BackgroundTasks, http_request: Request) -> Job:
        principal = authorize(http_request, Role.ENGINEER)
        job = repository.create(request.payload, principal.github_id)
        dispatch(job.job_id, tasks)
        return job

    @app.post("/api/v1/datasets", status_code=201, response_model=Dataset)
    async def upload_dataset(
        request: Request,
        file: UploadFile = File(),
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> Dataset:
        principal = authorize(request, Role.ENGINEER)
        try:
            return repository.create_dataset(
                file.filename or "upload", await file.read(), idempotency_key, principal.github_id
            )
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None

    def receive_batch(sender: str, records: list[dict[str, Any]], tasks: BackgroundTasks) -> LogReceipt:
        with intake.lock:
            now, job_id = clock(), None
            received = intake.receive(sender, records, now)
            content = intake.due(sender, now)
            if content is not None:
                service_owner = f"service:{sender}"
                dataset = repository.create_dataset("live.jsonl", content, None, service_owner)
                job_id = repository.analysis_request(dataset.dataset_id, None, service_owner).job_id
                dispatch(job_id, tasks)
                intake.started(sender, now)
                logger.info("live_analysis_started", app=sender, job_id=job_id)
        return LogReceipt(
            accepted=received.accepted,
            duplicates=received.duplicates,
            rejected=received.rejected,
            analysis_job_id=job_id,
        )

    @app.post("/api/v1/logs", status_code=202, response_model=LogReceipt)
    async def receive_logs(
        request: Request, tasks: BackgroundTasks, x_api_key: str | None = Header(default=None)
    ) -> LogReceipt:
        """Accept one small batch of live records from an app that has a key."""
        sender = app_for_key(ingest_keys or {}, x_api_key)
        if sender is None:  # checked before the body is read
            raise HTTPException(status_code=401, detail="missing or wrong X-API-Key")
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BATCH_BYTES:
                raise HTTPException(status_code=413, detail="batch exceeds 1 MiB")
        try:
            batch = LogBatch.model_validate_json(bytes(body))
        except ValidationError:
            raise HTTPException(
                status_code=422, detail=f'send {{"records": [...]}} with 1 to {MAX_BATCH_RECORDS} JSON objects'
            ) from None
        return await run_in_threadpool(receive_batch, sender, batch.records, tasks)

    @app.get("/api/v1/datasets/{dataset_id}/validation", response_model=dict[str, object])
    def validation_summary(dataset_id: str, request: Request) -> dict[str, object]:
        principal = authorize(request)
        dataset = repository.dataset(dataset_id, principal.github_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="dataset not found")
        return dataset.validation

    @app.post("/api/v1/datasets/{dataset_id}/analysis", status_code=202, response_model=Job)
    def analyze_dataset(
        dataset_id: str,
        tasks: BackgroundTasks,
        request: Request,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ) -> Job:
        principal = authorize(request, Role.ENGINEER)
        try:
            job = repository.analysis_request(dataset_id, idempotency_key, principal.github_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="dataset not found") from None
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        if job.status is JobStatus.QUEUED:
            dispatch(job.job_id, tasks)
        return job

    @app.post("/api/v1/analysis-jobs/{job_id}/retry", status_code=202, response_model=Job)
    def retry_job(job_id: str, tasks: BackgroundTasks, request: Request) -> Job:
        principal = authorize(request, Role.ENGINEER)
        if not repository.owns_job(job_id, principal.github_id):
            raise HTTPException(status_code=404, detail="analysis job not found")
        previous = repository.get(job_id)
        if previous is None:
            raise HTTPException(status_code=404, detail="analysis job not found")
        if previous.status not in {JobStatus.FAILED, JobStatus.CANCELLED}:
            raise HTTPException(status_code=409, detail="analysis job cannot be retried")
        job = repository.create(previous.payload, principal.github_id)
        dispatch(job.job_id, tasks)
        return job

    @app.get("/api/v1/analysis-jobs/{job_id}", response_model=Job)
    def get_job(job_id: str, request: Request) -> Job:
        principal = authorize(request)
        if not repository.owns_job(job_id, principal.github_id):
            raise HTTPException(status_code=404, detail="analysis job not found")
        job = repository.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="analysis job not found")
        return job

    @app.post("/api/v1/analysis-jobs/{job_id}/cancel", response_model=Job)
    def cancel_job(job_id: str, request: Request) -> Job:
        principal = authorize(request, Role.ENGINEER)
        if not repository.owns_job(job_id, principal.github_id):
            raise HTTPException(status_code=404, detail="analysis job not found")
        try:
            return repository.transition(job_id, JobStatus.CANCELLED)
        except KeyError:
            raise HTTPException(status_code=404, detail="analysis job not found") from None
        except ValueError:
            raise HTTPException(status_code=409, detail="analysis job cannot be cancelled") from None

    @app.post("/api/v1/analysis-jobs/{job_id}/artifacts", status_code=201, response_model=Artifact)
    def save_artifact(job_id: str, kind: ArtifactKind, payload: dict[str, object], request: Request) -> Artifact:
        principal = authorize(request, Role.ENGINEER)
        if not repository.owns_job(job_id, principal.github_id):
            raise HTTPException(status_code=404, detail="analysis job not found")
        try:
            return repository.save_artifact(job_id, kind, payload)
        except KeyError:
            raise HTTPException(status_code=404, detail="analysis job not found") from None

    @app.get("/api/v1/analysis-jobs/{job_id}/artifacts", response_model=tuple[Artifact, ...])
    def list_artifacts(job_id: str, request: Request) -> tuple[Artifact, ...]:
        principal = authorize(request)
        if not repository.owns_job(job_id, principal.github_id):
            raise HTTPException(status_code=404, detail="analysis job not found")
        return repository.artifacts(job_id)

    def page(kind: ArtifactKind, offset: int, limit: int, owner_id: str, filters: dict[str, str] | None = None) -> Page:
        items, total = repository.query_artifacts(kind, offset, limit, owner_id)
        if filters:
            items = tuple(
                item for item in items if all(str(item.payload.get(key, "")) == value for key, value in filters.items())
            )
            total = len(items)
        return Page(items=list(items), total=total, offset=offset, limit=limit)

    @app.get("/api/v1/incidents", response_model=Page)
    def list_incidents(
        request: Request,
        severity: str | None = None,
        status: str | None = None,
        layer: str | None = None,
        start_utc: str | None = None,
        end_utc: str | None = None,
        offset: int = 0,
        limit: int = 50,
    ) -> Page:
        filters = {
            key: value for key, value in {"severity": severity, "status": status, "layer": layer}.items() if value
        }
        principal = authorize(request)
        response = page(
            ArtifactKind.INCIDENT, 0, -1, principal.github_id, filters
        )  # filter every incident before paginating
        if start_utc or end_utc:
            response.items = [
                item
                for item in response.items
                if (not start_utc or str(item.payload.get("timestamp", "")) >= start_utc)
                and (not end_utc or str(item.payload.get("timestamp", "")) <= end_utc)
            ]
            response.total = len(response.items)
        response.items = response.items[offset : offset + min(limit, 100)]
        response.offset, response.limit = offset, min(limit, 100)
        return response

    @app.get("/api/v1/incidents/{incident_id}", response_model=Artifact)
    def incident_detail(incident_id: str, request: Request) -> Artifact:
        principal = authorize(request)
        incident = repository.artifact(ArtifactKind.INCIDENT, incident_id, principal.github_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        return incident

    @app.get("/api/v1/incidents/{incident_id}/similar", response_model=tuple[SimilarIncident, ...])
    def similar_incidents(incident_id: str, request: Request) -> tuple[SimilarIncident, ...]:
        """Earlier explained incidents with the same layer, component and errors, best match first."""
        principal = authorize(request)
        current = repository.artifact(ArtifactKind.INCIDENT, incident_id, principal.github_id)
        if current is None:
            raise HTTPException(status_code=404, detail="incident not found")

        def events(incident: Artifact) -> list[dict[str, object]]:
            ids = set(cast(list[str], incident.payload.get("event_ids") or []))
            return [
                item.payload
                for item in repository.artifacts(incident.job_id)
                if item.kind is ArtifactKind.EVENT and item.payload.get("event_id") in ids
            ]

        earlier = [
            item
            for item in repository.query_artifacts(ArtifactKind.INCIDENT, 0, -1, principal.github_id)[0]
            if item.payload.get("analysis_outcome") == "rca_reported" and could_match(current.payload, item.payload)
        ]
        earlier.sort(key=lambda item: str(item.payload.get("timestamp")), reverse=True)
        matches: dict[str, SimilarIncident] = {}
        current_events = events(current) if earlier else []
        # shortcut: compares the 50 newest candidates per request; store the error signals once histories grow beyond that.
        for item in earlier[:SIMILAR_CANDIDATES]:
            match = compare(current.payload, current_events, item.payload, events(item))
            # The same logs analyzed again are one earlier incident, not several.
            if match and str(item.payload["incident_id"]) not in matches:
                matches[str(item.payload["incident_id"])] = SimilarIncident(
                    artifact_id=item.artifact_id,
                    summary=str(item.payload.get("summary", "")),
                    timestamp=str(item.payload["timestamp"]),
                    score=match.score,
                    layers=match.layers,
                    components=match.components,
                    signals=match.signals,
                )
        return tuple(sorted(matches.values(), key=lambda item: -item.score)[:SIMILAR_LIMIT])

    def rollback_evidence(
        incident_id: str, owner_id: str,
    ) -> tuple[str, dict[str, object] | None, list[dict[str, object]], list[dict[str, object]]]:
        """The incident's key, report, own events and all analyzed logs. Re-analyzed logs share one key, so one attempt."""
        incident = repository.artifact(ArtifactKind.INCIDENT, incident_id, owner_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        incident_key = str(incident.payload.get("incident_id"))
        key, ids = f"{owner_id}:{incident_key}", set(cast(list[str], incident.payload.get("event_ids") or []))
        items = repository.artifacts(incident.job_id)
        report = next(
            (item.payload for item in items if item.kind is ArtifactKind.REPORT and item.payload.get("incident_id") == incident_key),
            None,
        )
        logs = [item.payload for item in items if item.kind is ArtifactKind.EVENT]
        return key, report, [item for item in logs if item.get("event_id") in ids], logs

    @app.get("/api/v1/incidents/{incident_id}/rollback")
    def rollback_status(incident_id: str, request: Request) -> Rollback | dict[str, object]:
        """What happened, or whether undoing the latest deployment would be safe. Never changes the shop."""
        principal = authorize(request)
        incident = repository.artifact(ArtifactKind.INCIDENT, incident_id, principal.github_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        if shop is None:
            saved = app.state.rollback_controller.get(incident_id)
            return saved or {"incident_id": incident_id, "status": "not_started"}
        key, report, events, logs = rollback_evidence(incident_id, principal.github_id)
        saved = repository.rollback(key)
        if saved and (saved.state != "blocked" or shop is None or report is None):
            return saved
        if shop is None or report is None:
            return Rollback(state="off")
        try:
            decision = plan(report, events, shop.run("history", timeout=60), logs)
        except RollbackError as error:
            return saved or Rollback(state="unavailable", detail={"message": str(error)})
        if saved:  # nothing was changed, so it can be approved again for what is deployed now
            return saved.model_copy(update={"detail": {**saved.detail, **decision}})
        return Rollback(state="ready" if decision["safe"] else "unsafe", detail=decision)

    @app.post("/api/v1/incidents/{incident_id}/rollback", status_code=202)
    def run_incident_rollback(
        incident_id: str, request: Request, tasks: BackgroundTasks, approval: RollbackApproval | None = None,
    ) -> Rollback | dict[str, object]:
        principal = authorize(request, Role.ENGINEER)
        incident = repository.artifact(ArtifactKind.INCIDENT, incident_id, principal.github_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        if shop is None:
            event_ids = artifact_event_ids(incident.payload)
            events = [
                item.payload for item in repository.artifacts(incident.job_id)
                if item.kind is ArtifactKind.EVENT and str(item.payload.get("event_id", "")) in event_ids
            ]
            result = app.state.rollback_controller.execute(incident_id, principal.github_id, incident.payload, events)
            if result.get("status") in {"unsafe", "rollback_failed", "not_recovered", "recovery_unverified"}:
                logger.warning("automatic_rollback_needs_engineer", incident_id=incident_id, status=result.get("status"))
            return result
        key, report, events, logs = rollback_evidence(incident_id, principal.github_id)
        if report is None or approval is None:
            raise HTTPException(status_code=409, detail="rollback is not set up for this incident")
        approver = principal.name or principal.login
        if not repository.claim_rollback(key, approver):
            raise HTTPException(status_code=409, detail="this incident already had its rollback attempt")

        def run() -> None:
            try:
                state, detail = carry_out(shop, report, events, approval.version, logs)
            except Exception as error:  # the attempt must never stay "running"
                logger.error("shop_rollback_failed", error_type=type(error).__name__)
                state, detail = "not_recovered", {"message": "The rollback stopped unexpectedly. Check the shop now."}
            for wait in (1, 4, 10, 0):  # the shop has already changed, so a busy database must not lose the result
                try:
                    repository.finish_rollback(key, state, detail)
                except SQLAlchemyError as error:
                    logger.error("shop_rollback_not_saved", state=state, error_type=type(error).__name__)
                    time.sleep(wait)
                else:
                    logger.info("shop_rollback_finished", state=state)
                    return
            logger.critical("shop_rollback_result_lost", incident_key=key, state=state)

        tasks.add_task(run)
        return cast(Rollback, repository.rollback(key))

    @app.get("/api/v1/incidents/{incident_id}/reviews", response_model=IncidentReviews)
    def incident_reviews(incident_id: str, request: Request) -> IncidentReviews:
        principal = authorize(request)
        incident = repository.artifact(ArtifactKind.INCIDENT, incident_id, principal.github_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        try:
            targets = repository.incident_reviews(incident_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="incident not found") from None
        return IncidentReviews(incident_id=incident_id, targets=targets)

    @app.post("/api/v1/incidents/{incident_id}/reviews", status_code=201, response_model=ReviewDecision)
    def save_incident_review(incident_id: str, request: ReviewDecisionRequest, http_request: Request) -> ReviewDecision:
        principal = authorize(http_request, Role.ENGINEER)
        incident = repository.artifact(ArtifactKind.INCIDENT, incident_id, principal.github_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        try:
            return repository.save_review(
                incident_id,
                request.target,
                principal,
                request.decision,
            )
        except KeyError:
            raise HTTPException(status_code=404, detail="incident not found") from None
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None

    @app.delete("/api/v1/incidents/{incident_id}/reviews", status_code=201, response_model=ReviewDecision)
    def clear_incident_review(incident_id: str, target: str, request: Request) -> ReviewDecision:
        principal = authorize(request, Role.ENGINEER)
        incident = repository.artifact(ArtifactKind.INCIDENT, incident_id, principal.github_id)
        if incident is None:
            raise HTTPException(status_code=404, detail="incident not found")
        try:
            return repository.save_review(incident_id, target, principal, "cleared")
        except KeyError:
            raise HTTPException(status_code=404, detail="incident not found") from None
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None

    @app.get("/api/v1/findings", response_model=Page)
    def list_findings(request: Request, offset: int = 0, limit: int = 50) -> Page:
        principal = authorize(request)
        return page(ArtifactKind.FINDING, offset, min(limit, 100), principal.github_id)

    @app.get("/api/v1/evidence", response_model=Page)
    def list_evidence(request: Request, offset: int = 0, limit: int = 50) -> Page:
        principal = authorize(request)
        return page(ArtifactKind.EVENT, offset, min(limit, 100), principal.github_id)

    @app.get("/api/v1/graphs/{graph_id}", response_model=Artifact)
    def graph_detail(graph_id: str, request: Request) -> Artifact:
        principal = authorize(request)
        graph = repository.artifact(ArtifactKind.GRAPH, graph_id, principal.github_id)
        if graph is None:
            raise HTTPException(status_code=404, detail="graph not found")
        return graph

    @app.get("/api/v1/reports/{report_id}", response_model=Artifact)
    def report_detail(report_id: str, request: Request) -> Artifact:
        principal = authorize(request)
        report = repository.artifact(ArtifactKind.REPORT, report_id, principal.github_id)
        if report is None:
            raise HTTPException(status_code=404, detail="report not found")
        return report

    @app.post("/api/v1/analysis-jobs/{job_id}/uploads", status_code=201, response_model=Upload)
    def save_upload(
        job_id: str,
        request: Request,
        filename: str,
        content: bytes = Body(),
        content_type: str = "application/octet-stream",
    ) -> Upload:
        principal = authorize(request, Role.ENGINEER)
        if not repository.owns_job(job_id, principal.github_id):
            raise HTTPException(status_code=404, detail="analysis job not found")
        try:
            return repository.save_upload(job_id, filename, content_type, content)
        except KeyError:
            raise HTTPException(status_code=404, detail="analysis job not found") from None
        except ValueError:
            raise HTTPException(status_code=422, detail="invalid upload filename") from None

    @app.get("/api/v1/analysis-jobs/{job_id}/uploads/{upload_id}")
    def get_upload(job_id: str, upload_id: str, request: Request) -> Response:
        principal = authorize(request)
        if not repository.owns_job(job_id, principal.github_id):
            raise HTTPException(status_code=404, detail="upload not found")
        stored = repository.upload_content(job_id, upload_id)
        if stored is None:
            raise HTTPException(status_code=404, detail="upload not found")
        upload, content = stored
        return Response(
            content=content,
            media_type=upload.content_type,
            headers={"Content-Disposition": f'attachment; filename="{upload.filename}"'},
        )

    return app


def main() -> None:
    database: Path | str = os.getenv("CLOUDRCA_DATABASE_URL") or Path(
        os.getenv("CLOUDRCA_API_DATABASE", "data/cloudrca.sqlite3")
    )
    queue_url = os.getenv("CLOUDRCA_JOB_QUEUE_URL", "").strip()
    host, port = os.getenv("CLOUDRCA_API_HOST", "127.0.0.1"), int(os.getenv("CLOUDRCA_API_PORT", "8000"))
    if queue_url:
        from .job_queue import SqsJobQueue

        uvicorn.run(
            create_app(
                database,
                queue=SqsJobQueue(queue_url),
                blobs=blob_store_from_env(),
                ingest_keys=load_intake_keys(os.environ),
                shop=load_shop(os.environ),
            ),
            host=host,
            port=port,
        )
        return
    from .pipeline import build_production_pipeline

    runner = build_production_pipeline(JobRepository(database).dataset_content)
    uvicorn.run(create_app(database, runner, ingest_keys=load_intake_keys(os.environ), shop=load_shop(os.environ)), host=host, port=port)
