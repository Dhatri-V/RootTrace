"""Shared presentation and HTTP client primitives for the local Streamlit dashboard."""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from .api import Artifact, Dataset, Job, Page

ModelT = TypeVar("ModelT", bound=BaseModel)


class DashboardSettings(BaseModel):
    """Local dashboard settings, configurable without embedding environment-specific URLs."""

    model_config = ConfigDict(extra="forbid")

    backend_url: str = Field(default="http://127.0.0.1:8000")
    timeout_seconds: float = Field(default=5.0, gt=0, le=60)

    @field_validator("backend_url")
    @classmethod
    def backend_url_must_be_http(cls, value: str) -> str:
        normalized = value.rstrip("/")
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("backend_url must be an absolute http or https URL")
        return normalized

    @classmethod
    def from_environment(cls) -> DashboardSettings:
        return cls(backend_url=os.getenv("CLOUDRCA_BACKEND_URL", "http://127.0.0.1:8000"))


class BackendClientError(RuntimeError):
    """A safe, user-displayable failure when the local API is unavailable or malformed."""


class BackendClient:
    """Small client boundary used by Streamlit pages."""

    def __init__(self, settings: DashboardSettings, session_cookie: str | None = None) -> None:
        self._settings = settings
        self._session_cookie = session_cookie
        self._csrf_token: str | None = None
        self.user: dict[str, object] | None = None
        if session_cookie:
            try:
                identity = self._request_json(Request(self._url("/auth/me"), headers=self._headers()))
                csrf = identity.get("csrf_token")
                user = identity.get("user")
                self._csrf_token = csrf if isinstance(csrf, str) else None
                self.user = user if isinstance(user, dict) else None
            except BackendClientError:
                self._csrf_token = None

    @property
    def authenticated(self) -> bool:
        return bool(self._session_cookie and self._csrf_token and self.user)

    @property
    def can_analyze(self) -> bool:
        return bool(self.user and self.user.get("role") in {"engineer", "admin"})

    def _headers(self, extra: Mapping[str, str] | None = None, *, unsafe: bool = False) -> dict[str, str]:
        headers = {"Accept": "application/json", **(dict(extra) if extra else {})}
        if self._session_cookie:
            headers["Cookie"] = f"roottrace_session={self._session_cookie}"
        if unsafe and self._csrf_token:
            headers["X-CSRF-Token"] = self._csrf_token
        return headers

    def health(self) -> dict[str, object]:
        return self.get_json("/healthz")

    def get_json(self, path: str) -> dict[str, object]:
        return self._request_json(Request(self._url(path), headers=self._headers()))

    def upload_dataset(self, filename: str, content: bytes, content_type: str) -> Dataset:
        boundary = f"cloudrca-{uuid4().hex}"
        safe_filename = filename.replace('"', "_").replace("\r", "_").replace("\n", "_")
        body = b"".join(
            (
                f"--{boundary}\r\n".encode(),
                f'Content-Disposition: form-data; name="file"; filename="{safe_filename}"\r\n'.encode(),
                f"Content-Type: {content_type}\r\n\r\n".encode(),
                content,
                f"\r\n--{boundary}--\r\n".encode(),
            )
        )
        request = Request(
            self._url("/api/v1/datasets"),
            data=body,
            headers=self._headers({"Content-Type": f"multipart/form-data; boundary={boundary}"}, unsafe=True),
            method="POST",
        )
        return self._model(Dataset, request)

    def start_analysis(self, dataset_id: str) -> Job:
        return self._model(Job, Request(self._url(f"/api/v1/datasets/{dataset_id}/analysis"), data=b"", headers=self._headers(unsafe=True), method="POST"))

    def get_job(self, job_id: str) -> Job:
        return self._model(Job, Request(self._url(f"/api/v1/analysis-jobs/{job_id}"), headers=self._headers()))

    def cancel_job(self, job_id: str) -> Job:
        return self._model(Job, Request(self._url(f"/api/v1/analysis-jobs/{job_id}/cancel"), data=b"", headers=self._headers(unsafe=True), method="POST"))

    def retry_job(self, job_id: str) -> Job:
        return self._model(Job, Request(self._url(f"/api/v1/analysis-jobs/{job_id}/retry"), data=b"", headers=self._headers(unsafe=True), method="POST"))

    def list_incidents(self, filters: Mapping[str, str], offset: int = 0, limit: int = 20) -> Page:
        query = {key: value for key, value in filters.items() if value}
        query.update({"offset": str(offset), "limit": str(limit)})
        return self._model(Page, Request(self._url(f"/api/v1/incidents?{urlencode(query)}"), headers=self._headers()))

    def incident(self, incident_id: str) -> Artifact:
        return self._model(Artifact, Request(self._url(f"/api/v1/incidents/{incident_id}"), headers=self._headers()))

    def list_findings(self) -> Page:
        return self._model(Page, Request(self._url("/api/v1/findings"), headers=self._headers()))

    def list_evidence(self) -> Page:
        return self._model(Page, Request(self._url("/api/v1/evidence"), headers=self._headers()))

    def job_artifacts(self, job_id: str) -> list[Artifact]:
        request = Request(self._url(f"/api/v1/analysis-jobs/{job_id}/artifacts"), headers=self._headers())
        try:
            return TypeAdapter(list[Artifact]).validate_python(self._request_payload(request))
        except ValidationError as error:
            raise BackendClientError("The CloudRCA backend returned an unexpected response.") from error

    def report(self, report_id: str) -> Artifact:
        return self._model(Artifact, Request(self._url(f"/api/v1/reports/{report_id}"), headers=self._headers()))

    def _model(self, model: type[ModelT], request: Request) -> ModelT:
        try:
            return model.model_validate(self._request_json(request))
        except ValidationError as error:
            raise BackendClientError("The CloudRCA backend returned an unexpected response.") from error

    def _url(self, path: str) -> str:
        if not path.startswith("/"):
            raise ValueError("API paths must start with '/'")
        return f"{self._settings.backend_url}{path}"

    def _request_json(self, request: Request) -> dict[str, object]:
        payload = self._request_payload(request)
        if not isinstance(payload, dict):
            raise BackendClientError("The CloudRCA backend returned an unexpected response.")
        return payload

    def _request_payload(self, request: Request) -> object:
        try:
            with urlopen(request, timeout=self._settings.timeout_seconds) as response:  # noqa: S310 - configured local API URL
                payload: object = json.loads(response.read().decode("utf-8"))
        except (HTTPError, URLError, TimeoutError, UnicodeDecodeError, json.JSONDecodeError) as error:
            raise BackendClientError("The CloudRCA backend is unavailable or returned an invalid response.") from error
        return payload

def format_utc(timestamp: datetime) -> str:
    """Return a consistently labelled UTC timestamp for dashboard evidence."""
    if timestamp.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return timestamp.astimezone(UTC).isoformat().replace("+00:00", " UTC")


def display_label(value: str) -> str:
    """Turn stable API values such as ``in_progress`` into readable labels."""
    return value.replace("_", " ").replace("-", " ").title()


def evidence_label(event_ids: tuple[str, ...]) -> str:
    """Render event evidence consistently without losing the source identifiers."""
    if not event_ids:
        return "Evidence: none"
    return f"Evidence: {', '.join(event_ids)}"


def incident_summary(incident: Mapping[str, object]) -> str:
    """Use the API's supported fields to provide a safe concise incident label."""
    for key in ("probable_cause", "summary", "title", "incident_id"):
        value = incident.get(key)
        if isinstance(value, str) and value:
            return value
    return "Incident details are not yet available."


def layer_state(payload: Mapping[str, object], layer: str) -> str:
    """Show only layer availability directly represented by the persisted incident."""
    affected = payload.get("affected_layers", payload.get("layers", payload.get("layer")))
    if isinstance(affected, str):
        return "available" if affected == layer else "not reported"
    if isinstance(affected, list | tuple | set | frozenset):
        return "available" if layer in affected else "not reported"
    return "not reported"


def severity_tone(severity: str) -> str:
    """Map known severity values to Streamlit's accessible built-in status tones."""
    return {"critical": "error", "high": "warning", "medium": "info", "low": "success"}.get(severity.lower(), "info")


@dataclass(frozen=True, slots=True)
class IncidentEvidence:
    """One incident's own persisted findings, events, graph, and report from its analysis job."""

    findings: tuple[Artifact, ...]
    events: tuple[Artifact, ...]
    graph: Artifact | None
    report: Artifact | None


def incident_evidence(incident: Artifact, job_artifacts: Sequence[Artifact]) -> IncidentEvidence:
    """Scope a job's artifacts to one incident by its identifier and cited event IDs."""
    incident_id = incident.payload.get("incident_id")
    raw_event_ids = incident.payload.get("event_ids")
    event_ids = {str(item) for item in raw_event_ids} if isinstance(raw_event_ids, list) else set()
    same_job = [item for item in job_artifacts if item.job_id == incident.job_id]

    def owned(kind: str) -> tuple[Artifact, ...]:
        return tuple(item for item in same_job if item.kind.value == kind and incident_id and item.payload.get("incident_id") == incident_id)

    graphs, reports = owned("graph"), owned("report")
    return IncidentEvidence(
        findings=owned("finding"),
        events=tuple(item for item in same_job if item.kind.value == "event" and str(item.payload.get("event_id")) in event_ids),
        graph=graphs[0] if graphs else None,
        report=reports[0] if reports else None,
    )


def job_run_summary(job_artifacts: Sequence[Artifact]) -> dict[str, object]:
    """Return the pipeline's persisted run summary, or an empty mapping when none was recorded."""
    return next((item.payload for item in job_artifacts if item.kind.value == "run"), {})


def outcome_tone(outcome: str) -> str:
    """Map pipeline analysis outcomes to Streamlit tones; failures are never shown as success."""
    return {"rca_reported": "success", "no_anomaly_detected": "success", "insufficient_evidence": "info"}.get(outcome, "error")


@dataclass(frozen=True, slots=True)
class WalkthroughStep:
    """One stage of an analysis, described only from what the pipeline persisted."""

    title: str
    status: str  # done, skipped, or failed
    lines: tuple[str, ...]


SPECIALISTS = (("A1", "database", "Database agent"), ("A2", "vm_guest_os", "VM agent"), ("A3", "host_hypervisor", "Hypervisor agent"))


def _mapping(value: object) -> Mapping[str, object]:
    return value if isinstance(value, Mapping) else {}


def _items(value: object) -> list[Mapping[str, object]]:
    return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []


def _confidence(value: object) -> str:
    confidence = _mapping(value)
    level, score = confidence.get("level"), confidence.get("score")
    if level is None and score is None:
        return ""
    return f" (confidence {level or 'n/a'}, {score if score is not None else 'n/a'})"


def agent_walkthrough(incident: Artifact, job_artifacts: Sequence[Artifact]) -> tuple[WalkthroughStep, ...]:
    """Explain step by step how one incident was analyzed, using only persisted artifacts."""
    run = job_run_summary(job_artifacts)
    scoped = incident_evidence(incident, job_artifacts)
    payload = incident.payload
    steps: list[WalkthroughStep] = []

    counts = _mapping(run.get("normalization"))
    steps.append(WalkthroughStep(
        "Read and clean the data",
        "done" if counts else "skipped",
        (f"{counts.get('input', '?')} records read: {counts.get('accepted', 0)} kept, {counts.get('rejected', 0)} rejected, "
         f"{counts.get('duplicates', 0)} duplicates skipped.",) if counts else ("No run summary was recorded.",),
    ))

    routing = _mapping(run.get("routing"))
    steps.append(WalkthroughStep(
        "Route each event to a layer",
        "done" if routing else "skipped",
        ("Events per layer: " + ", ".join(f"{display_label(str(layer))} {count}" for layer, count in routing.items()) + ".",)
        if routing else ("No routing summary was recorded.",),
    ))

    window = _mapping(payload.get("time_window"))
    anomalies = _mapping(payload.get("anomaly_signals"))
    event_ids = payload.get("event_ids")
    group_lines = [f"{len(event_ids) if isinstance(event_ids, list) else 0} related events grouped into this incident"
                   + (f", {window.get('start')} to {window.get('end')}." if window else ".")]
    if anomalies.get("count") is not None:
        group_lines.append(f"{anomalies.get('count')} anomaly signals found (errors, CPU at or above 90%, saturation, and similar checks).")
    steps.append(WalkthroughStep("Group events into an incident", "done", tuple(group_lines)))

    executions = {str(item.get("specialist")): item for item in _items(_mapping(payload.get("specialist_workflow")).get("executions"))}
    for code, layer, name in SPECIALISTS:
        execution = executions.get(code)
        findings = [item.payload for item in scoped.findings if item.payload.get("specialist") == code]
        if execution is None:
            steps.append(WalkthroughStep(f"{name} ({code})", "skipped", (f"Not run: this incident has no {display_label(layer)} events.",)))
            continue
        status = str(execution.get("status", "unknown"))
        lines = [f"Status: {display_label(status)} after {execution.get('attempt_count', 1)} attempt(s)."]
        for finding in findings:
            detail = _mapping(finding.get("finding"))
            lines.append(f"Found {display_label(str(detail.get('error_type', 'issue')))}{_confidence(detail.get('confidence'))}.")
            lines.extend(f"Saw: {item.get('statement')}" for item in _items(detail.get("observations"))[:2])
        if execution.get("error_code"):
            lines.append(f"Error: {execution.get('error_code')}")
        steps.append(WalkthroughStep(f"{name} ({code})", "done" if status == "success" else "failed", tuple(lines)))

    graph = scoped.graph.payload if scoped.graph else {}
    edges = _items(graph.get("edges"))
    steps.append(WalkthroughStep(
        "Correlate across layers",
        "done" if graph else "skipped",
        (f"{len(_items(graph.get('nodes')))} events linked by {len(edges)} candidate cause-and-effect edges"
         + (f"; strongest edge score {max(float(str(edge.get('score', 0))) for edge in edges):.2f}." if edges else "."),)
        if graph else ("No correlation graph was recorded.",),
    ))

    report = scoped.report.payload if scoped.report else {}
    if not report:
        outcome = display_label(str(payload.get("analysis_outcome", "unknown")))
        steps.append(WalkthroughStep("Main RCA agent", "skipped", (f"No report: analysis outcome was {outcome}.",)))
        return tuple(steps)
    runtime = _mapping(report.get("runtime"))
    lines = []
    if runtime.get("model"):
        lines.append(f"Model: {runtime.get('model')} via {runtime.get('harness', 'harness')}.")
    lines.append(f"Root cause: {report.get('probable_root_cause')}{_confidence(report.get('confidence'))}")
    lines.extend(f"Cause → effect: {item.get('summary')}" for item in _items(report.get("causal_chain")))
    lines.extend(f"Ruled less likely: {item.get('summary')}{_confidence(item.get('confidence'))}"
                 for item in _items(report.get("alternative_hypotheses")))
    lines.extend(f"Suggested fix ({item.get('kind')}): {item.get('action')}" for item in _items(report.get("remediations")))
    lines.append("Every claim cites evidence IDs from the input; the report is rejected if it cites an unknown ID.")
    steps.append(WalkthroughStep("Main RCA agent", "done", tuple(lines)))
    return tuple(steps)
