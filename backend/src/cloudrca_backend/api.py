"""Versioned FastAPI API with durable analysis jobs and artifacts (SQLite locally, PostgreSQL on AWS)."""

from __future__ import annotations

import enum
import hashlib
import json
import os
import secrets
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import structlog
import uvicorn
from fastapi import BackgroundTasks, Body, Depends, FastAPI, File, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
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
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.pool import NullPool
from starlette.middleware.sessions import SessionMiddleware

from .auth import AuthRepository, Role, authorize, github_authorize_url, github_profile, session_max_age
from .blob_store import BlobStore, blob_store_from_env
from .job_queue import JobQueue

logger = structlog.get_logger(__name__)
SCHEMA_VERSION = 3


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


class Page(BaseModel):
    items: list[Artifact]
    total: int
    offset: int
    limit: int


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
    "analysis_jobs", metadata,
    Column("job_id", Text, primary_key=True), Column("status", Text, nullable=False),
    Column("created_at", Text, nullable=False), Column("updated_at", Text, nullable=False),
    Column("payload", Text, nullable=False), Column("error", Text), Column("owner_id", Text),
)
artifacts_table = Table(
    "analysis_artifacts", metadata,
    Column("artifact_id", Text, primary_key=True), Column("job_id", Text, ForeignKey("analysis_jobs.job_id"), nullable=False),
    Column("kind", Text, nullable=False), Column("payload", Text, nullable=False),
)
uploads_table = Table(
    "analysis_uploads", metadata,
    Column("upload_id", Text, primary_key=True), Column("job_id", Text, ForeignKey("analysis_jobs.job_id"), nullable=False),
    Column("filename", Text, nullable=False), Column("content_type", Text, nullable=False),
    Column("content", LargeBinary, nullable=False), Column("sha256", Text, nullable=False),
)
datasets_table = Table(
    "datasets", metadata,
    Column("dataset_id", Text, primary_key=True), Column("idempotency_key", Text, unique=True),
    Column("filename", Text, nullable=False), Column("content", LargeBinary, nullable=False),
    Column("sha256", Text, nullable=False), Column("validation", Text, nullable=False), Column("owner_id", Text),
)
requests_table = Table(
    "analysis_requests", metadata,
    Column("idempotency_key", Text, primary_key=True), Column("dataset_id", Text, nullable=False),
    Column("job_id", Text, nullable=False),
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
    return Artifact(artifact_id=str(row.artifact_id), job_id=str(row.job_id), kind=ArtifactKind(str(row.kind)), payload=json.loads(str(row.payload)))


def _dataset(row: Row[Any]) -> Dataset:
    return Dataset(dataset_id=str(row.dataset_id), filename=str(row.filename), sha256=str(row.sha256), validation=json.loads(str(row.validation)))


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
                if "owner_id" not in {column["name"] for column in inspect(connection).get_columns(table_name)}:
                    connection.exec_driver_sql(f"ALTER TABLE {table_name} ADD COLUMN owner_id TEXT")
        with self.engine.begin() as connection:
            if connection.execute(select(schema_versions.c.version).where(schema_versions.c.version == SCHEMA_VERSION)).first() is None:
                connection.execute(insert(schema_versions).values(version=SCHEMA_VERSION))

    def create(self, payload: dict[str, object], owner_id: str | None = None) -> Job:
        now, job_id = datetime.now(UTC), str(uuid4())
        with self.engine.begin() as connection:
            connection.execute(insert(jobs_table).values(
                job_id=job_id, status=JobStatus.QUEUED.value, created_at=now.isoformat(), updated_at=now.isoformat(),
                payload=json.dumps(payload), error=None, owner_id=owner_id,
            ))
        return Job(job_id=job_id, status=JobStatus.QUEUED, created_at=now, updated_at=now, payload=payload)

    def get(self, job_id: str) -> Job | None:
        with self.engine.connect() as connection:
            row = connection.execute(select(jobs_table).where(jobs_table.c.job_id == job_id)).first()
        return self._job(row) if row else None

    def owns_job(self, job_id: str, owner_id: str) -> bool:
        with self.engine.connect() as connection:
            return connection.execute(select(jobs_table.c.job_id).where(jobs_table.c.job_id == job_id, jobs_table.c.owner_id == owner_id)).first() is not None

    def transition(self, job_id: str, status: JobStatus, error: str | None = None) -> Job:
        current = self.get(job_id)
        if current is None:
            raise KeyError(job_id)
        if status not in TRANSITIONS.get(current.status, set()):
            raise ValueError(f"invalid transition {current.status.value} -> {status.value}")
        now = datetime.now(UTC)
        with self.engine.begin() as connection:
            connection.execute(
                update(jobs_table).where(jobs_table.c.job_id == job_id).values(status=status.value, updated_at=now.isoformat(), error=error)
            )
        logger.info("analysis_job_transitioned", job_id=job_id, status=status.value)
        return self.get(job_id) or current

    def save_artifact(self, job_id: str, kind: ArtifactKind, payload: dict[str, object]) -> Artifact:
        if self.get(job_id) is None:
            raise KeyError(job_id)
        artifact = Artifact(artifact_id=str(uuid4()), job_id=job_id, kind=kind, payload=payload)
        with self.engine.begin() as connection:
            connection.execute(insert(artifacts_table).values(
                artifact_id=artifact.artifact_id, job_id=job_id, kind=kind.value, payload=json.dumps(payload)
            ))
        return artifact

    def save_artifacts(self, job_id: str, items: tuple[tuple[ArtifactKind, dict[str, object]], ...]) -> int:
        """Persist one job's generated artifacts in a single transaction, so a failure stores none of them."""
        if self.get(job_id) is None:
            raise KeyError(job_id)
        rows = [{"artifact_id": str(uuid4()), "job_id": job_id, "kind": kind.value, "payload": json.dumps(payload)} for kind, payload in items]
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
                select(artifacts_table).where(artifacts_table.c.job_id == job_id).order_by(artifacts_table.c.artifact_id)
            ).all()
        return tuple(_artifact(row) for row in rows)

    def query_artifacts(self, kind: ArtifactKind, offset: int, limit: int, owner_id: str | None = None) -> tuple[tuple[Artifact, ...], int]:
        base = select(artifacts_table).join(jobs_table, artifacts_table.c.job_id == jobs_table.c.job_id).where(artifacts_table.c.kind == kind.value)
        if owner_id is not None:
            base = base.where(jobs_table.c.owner_id == owner_id)
        query = base.order_by(artifacts_table.c.artifact_id).offset(offset)
        if limit >= 0:  # a negative limit means "no limit", as in SQLite's LIMIT -1
            query = query.limit(limit)
        with self.engine.connect() as connection:
            total = int(connection.execute(
                select(func.count()).select_from(artifacts_table.join(jobs_table, artifacts_table.c.job_id == jobs_table.c.job_id)).where(
                    artifacts_table.c.kind == kind.value, *([jobs_table.c.owner_id == owner_id] if owner_id is not None else [])
                )
            ).scalar_one())
            rows = connection.execute(query).all()
        return tuple(_artifact(row) for row in rows), total

    def artifact(self, kind: ArtifactKind, artifact_id: str, owner_id: str | None = None) -> Artifact | None:
        query = select(artifacts_table).join(jobs_table, artifacts_table.c.job_id == jobs_table.c.job_id).where(
            artifacts_table.c.kind == kind.value, artifacts_table.c.artifact_id == artifact_id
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
            upload_id=str(uuid4()), job_id=job_id, filename=filename, content_type=content_type,
            size=len(content), sha256=hashlib.sha256(content).hexdigest(),
        )
        with self.engine.begin() as connection:
            connection.execute(insert(uploads_table).values(
                upload_id=upload.upload_id, job_id=job_id, filename=filename, content_type=content_type,
                content=content, sha256=upload.sha256,
            ))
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
            upload_id=str(row.upload_id), job_id=str(row.job_id), filename=str(row.filename), content_type=str(row.content_type),
            size=len(content), sha256=str(row.sha256),
        ), content

    def ready(self) -> bool:
        try:
            with self.engine.connect() as connection:
                return connection.execute(select(func.max(schema_versions.c.version))).scalar() == SCHEMA_VERSION
        except SQLAlchemyError:
            return False

    def create_dataset(self, filename: str, content: bytes, idempotency_key: str | None, owner_id: str | None = None) -> Dataset:
        storage_key = f"{owner_id}:{idempotency_key}" if idempotency_key and owner_id else idempotency_key
        if idempotency_key:
            with self.engine.connect() as connection:
                row = connection.execute(select(datasets_table).where(datasets_table.c.idempotency_key == storage_key)).first()
            if row:
                return _dataset(row)
        validation = validate_dataset(filename, content)
        if not validation["valid"]:
            raise ValueError(str(validation["error"]))
        dataset = Dataset(dataset_id=str(uuid4()), filename=filename, sha256=hashlib.sha256(content).hexdigest(), validation=validation)
        stored = content
        if self.blobs is not None:
            self.blobs.put(dataset_key(dataset.dataset_id), content, "application/octet-stream")
            stored = b""  # the database keeps only the metadata; the file is in object storage
        with self.engine.begin() as connection:
            connection.execute(insert(datasets_table).values(
                dataset_id=dataset.dataset_id, idempotency_key=storage_key, filename=filename, content=stored,
                sha256=dataset.sha256, validation=json.dumps(validation), owner_id=owner_id,
            ))
        return dataset

    def dataset_content(self, dataset_id: str) -> tuple[str, bytes] | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(datasets_table.c.filename, datasets_table.c.content).where(datasets_table.c.dataset_id == dataset_id)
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
                row = connection.execute(select(requests_table).where(requests_table.c.idempotency_key == storage_key)).first()
            if row:
                if str(row.dataset_id) != dataset_id or not self.dataset(dataset_id, owner_id):
                    raise ValueError("idempotency key belongs to another dataset")
                return self.get(str(row.job_id)) or self.create({})
        if self.dataset(dataset_id, owner_id) is None:
            raise KeyError(dataset_id)
        job = self.create({"dataset_id": dataset_id, "stage": "queued"}, owner_id)
        if idempotency_key:
            with self.engine.begin() as connection:
                connection.execute(insert(requests_table).values(idempotency_key=storage_key, dataset_id=dataset_id, job_id=job.job_id))
        return job

    @staticmethod
    def _job(row: Row[Any]) -> Job:
        return Job(
            job_id=str(row.job_id), status=JobStatus(str(row.status)), created_at=datetime.fromisoformat(str(row.created_at)),
            updated_at=datetime.fromisoformat(str(row.updated_at)), payload=json.loads(str(row.payload)),
            error=str(row.error) if row.error is not None else None,
        )


def configured_jcode() -> bool:
    return shutil.which(os.getenv("CLOUDRCA_JCODE_BINARY", "jcode")) is not None


def configured_provider() -> bool:
    return bool(os.getenv(os.getenv("CLOUDRCA_GLM_API_KEY_ENV", "ZHIPU_API_KEY")))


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


def execute_job(repository: JobRepository, runner: AnalysisRunner, job_id: str) -> None:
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
) -> FastAPI:
    """With ``queue`` set, jobs go to the queue for the worker service instead of running inside the API."""
    repository = JobRepository(database, blobs)

    def api_access(request: Request) -> None:
        if request.url.path.startswith("/api/v1/"):
            minimum = Role.VIEWER if request.method in {"GET", "HEAD", "OPTIONS"} else Role.ENGINEER
            authorize(request, minimum)

    app = FastAPI(title="CloudRCA API", version="1.0.0", dependencies=[Depends(api_access)])
    session_secret = os.getenv("ROOTTRACE_SESSION_SECRET")
    production = os.getenv("CLOUDRCA_PROFILE") == "production"
    if not session_secret:
        if production:
            raise RuntimeError("ROOTTRACE_SESSION_SECRET is required in production")
        session_secret = os.urandom(32).hex()
    if production and len(session_secret.encode()) < 32:
        raise RuntimeError("ROOTTRACE_SESSION_SECRET must contain at least 32 bytes in production")
    secure_cookie = os.getenv("ROOTTRACE_COOKIE_SECURE", "true" if production else "false").lower() == "true"
    if production and not secure_cookie:
        raise RuntimeError("ROOTTRACE_COOKIE_SECURE must be true in production")
    app.add_middleware(
        SessionMiddleware, secret_key=session_secret, session_cookie="roottrace_session", max_age=session_max_age(),
        same_site="lax", https_only=secure_cookie,
    )
    app.state.auth_repository = AuthRepository(repository.engine)

    def oauth_redirect_uri(request: Request) -> str:
        configured = os.getenv("GITHUB_REDIRECT_URI")
        if configured:
            return configured
        if os.getenv("CLOUDRCA_PROFILE", "development") == "production":
            raise HTTPException(status_code=503, detail="GitHub OAuth is not configured")
        return str(request.url_for("github_callback"))

    @app.get("/auth/github")
    def github_sign_in(request: Request) -> RedirectResponse:
        if not os.getenv("GITHUB_CLIENT_ID") or not os.getenv("GITHUB_CLIENT_SECRET"):
            raise HTTPException(status_code=503, detail="GitHub OAuth is not configured")
        state, csrf_token = os.urandom(32).hex(), os.urandom(32).hex()
        request.session.clear()
        request.session.update({"oauth_state": state, "csrf_token": csrf_token})
        return RedirectResponse(github_authorize_url(state, oauth_redirect_uri(request)), status_code=302)

    @app.get("/auth/github/callback", name="github_callback")
    def github_callback(request: Request, code: str | None = None, state: str | None = None, error: str | None = None) -> RedirectResponse:
        expected = request.session.pop("oauth_state", None)
        csrf_token = request.session.get("csrf_token")
        if error or not code or not state or not isinstance(expected, str) or not secrets.compare_digest(expected, state):
            request.session.clear()
            raise HTTPException(status_code=401, detail="GitHub sign-in was not completed")
        try:
            principal = app.state.auth_repository.upsert_identity(github_profile(code, oauth_redirect_uri(request)))
        except HTTPException:
            request.session.clear()
            raise
        session_id = app.state.auth_repository.issue_session(principal.github_id)
        request.session.clear()
        request.session.update({"github_id": principal.github_id, "session_id": session_id, "csrf_token": csrf_token or os.urandom(32).hex()})
        return RedirectResponse("/ui/", status_code=303)

    @app.get("/auth/me")
    def current_identity(request: Request) -> dict[str, object]:
        principal = authorize(request)
        return {"user": principal.as_dict(), "csrf_token": request.session["csrf_token"]}

    @app.post("/auth/logout")
    def logout(request: Request) -> Response:
        authorize(request)
        expected = request.session.get("csrf_token")
        supplied = request.headers.get("x-csrf-token")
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
        return app.state.auth_repository.list_members()

    @app.put("/api/v1/team/members/{github_id}/role")
    def change_team_role(github_id: str, request: Request, body: dict[str, str] = Body()) -> dict[str, str | None]:
        actor = authorize(request, Role.ADMIN)
        try:
            role = Role[body.get("role", "").upper()]
        except KeyError:
            raise HTTPException(status_code=422, detail="role must be viewer, engineer, or admin") from None
        if github_id == actor.github_id and role < Role.ADMIN:
            raise HTTPException(status_code=409, detail="admins cannot remove their own admin role")
        try:
            member = app.state.auth_repository.set_role(github_id, role, actor.github_id)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from None
        if member is None:
            raise HTTPException(status_code=404, detail="team member not found")
        return member.as_dict()

    def dispatch(job_id: str, tasks: BackgroundTasks) -> None:
        if queue is None:
            tasks.add_task(execute_job, repository, runner, job_id)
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
        return {"ready": database_ready and jcode and provider, "database": database_ready, "jcode": jcode, "provider": provider}

    @app.post("/api/v1/analysis-jobs", status_code=202, response_model=Job)
    def create_job(request: CreateJob, tasks: BackgroundTasks, http_request: Request) -> Job:
        principal = authorize(http_request, Role.ENGINEER)
        job = repository.create(request.payload, principal.github_id)
        dispatch(job.job_id, tasks)
        return job

    @app.post("/api/v1/datasets", status_code=201, response_model=Dataset)
    async def upload_dataset(
        request: Request, file: UploadFile = File(), idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")
    ) -> Dataset:
        principal = authorize(request, Role.ENGINEER)
        try:
            return repository.create_dataset(file.filename or "upload", await file.read(), idempotency_key, principal.github_id)
        except ValueError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None

    @app.get("/api/v1/datasets/{dataset_id}/validation", response_model=dict[str, object])
    def validation_summary(dataset_id: str, request: Request) -> dict[str, object]:
        principal = authorize(request)
        dataset = repository.dataset(dataset_id, principal.github_id)
        if dataset is None:
            raise HTTPException(status_code=404, detail="dataset not found")
        return dataset.validation

    @app.post("/api/v1/datasets/{dataset_id}/analysis", status_code=202, response_model=Job)
    def analyze_dataset(dataset_id: str, tasks: BackgroundTasks, request: Request, idempotency_key: str | None = Header(default=None, alias="Idempotency-Key")) -> Job:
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
            items = tuple(item for item in items if all(str(item.payload.get(key, "")) == value for key, value in filters.items()))
            total = len(items)
        return Page(items=list(items), total=total, offset=offset, limit=limit)

    @app.get("/api/v1/incidents", response_model=Page)
    def list_incidents(
        request: Request,
        severity: str | None = None, status: str | None = None, layer: str | None = None,
        start_utc: str | None = None, end_utc: str | None = None, offset: int = 0, limit: int = 50
    ) -> Page:
        filters = {key: value for key, value in {"severity": severity, "status": status, "layer": layer}.items() if value}
        principal = authorize(request)
        response = page(ArtifactKind.INCIDENT, 0, -1, principal.github_id, filters)  # filter every incident before paginating
        if start_utc or end_utc:
            response.items = [item for item in response.items if (not start_utc or str(item.payload.get("timestamp", "")) >= start_utc) and (not end_utc or str(item.payload.get("timestamp", "")) <= end_utc)]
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
        job_id: str, request: Request, filename: str, content: bytes = Body(), content_type: str = "application/octet-stream"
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
        return Response(content=content, media_type=upload.content_type, headers={"Content-Disposition": f'attachment; filename="{upload.filename}"'})

    return app


def main() -> None:
    database: Path | str = os.getenv("CLOUDRCA_DATABASE_URL") or Path(os.getenv("CLOUDRCA_API_DATABASE", "data/cloudrca.sqlite3"))
    queue_url = os.getenv("CLOUDRCA_JOB_QUEUE_URL", "").strip()
    host, port = os.getenv("CLOUDRCA_API_HOST", "127.0.0.1"), int(os.getenv("CLOUDRCA_API_PORT", "8000"))
    if queue_url:
        from .job_queue import SqsJobQueue

        uvicorn.run(create_app(database, queue=SqsJobQueue(queue_url), blobs=blob_store_from_env()), host=host, port=port)
        return
    from .pipeline import build_production_pipeline

    runner = build_production_pipeline(JobRepository(database).dataset_content)
    uvicorn.run(create_app(database, runner), host=host, port=port)
