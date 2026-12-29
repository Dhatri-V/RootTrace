"""Deterministic deployment selection, separate from RCA agent output."""

from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .contracts import NormalizedEvent, Severity, UtcDateTime
from .roottrace_diff import redact_patch

Name = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")]
Revision = Annotated[str, Field(pattern=r"^(?:[a-fA-F0-9]{7,40}|[a-fA-F0-9]{64})$")]


class Deployment(BaseModel):
    # Rollback bookkeeping may include restored_version and rolled_back_version.
    model_config = ConfigDict(frozen=True, extra="ignore", str_strip_whitespace=True)
    service: Name
    version: Name
    commit: Revision
    author: Name
    deployed_at: UtcDateTime
    files_changed: tuple[Name, ...] = Field(max_length=512)
    # A six-field sender names the affected service directly. The lab's list,
    # including an explicit empty list, always takes precedence.
    services_changed: tuple[Name, ...] = Field(default_factory=lambda data: (data["service"],), max_length=64)
    summary: str = Field(default="", max_length=2048)
    action: Literal["deploy", "rollback"] = "deploy"
    previous_commit: Revision | None = None
    healthy: bool | None = Field(default=None, strict=True)
    diff: str | None = None

    @field_validator("diff", mode="before")
    @classmethod
    def sanitize(cls, value: object) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("Expected a unified diff")
        return redact_patch(value)

    @field_validator("files_changed")
    @classmethod
    def validate_paths(cls, paths: tuple[str, ...]) -> tuple[str, ...]:
        for path in paths:
            if "\\" in path or ":" in path or any(part in ("", ".", "..") for part in path.split("/")):
                raise ValueError("expected a relative Git path")
        return paths

    @property
    def storage_keys(self) -> set[str]:
        # Keep an unindexed record even for a no-op deployment. Empty service names
        # are invalid on events, so the storage row cannot mask a qualifying match.
        return {"", *self.services_changed}


Lookup = Callable[[str, datetime, datetime], Deployment | None]


class ErrorEvidence(BaseModel):
    event_id: str
    timestamp: UtcDateTime
    message: str


class ChangeLine(BaseModel):
    path: str
    old_line: int | None = None
    new_line: int | None = None
    text: str
    references: list[str] = Field(default_factory=list)


class Match(BaseModel):
    service: str
    deployment: Deployment
    elapsed_seconds: float
    reasons: list[str]
    errors: list[ErrorEvidence]
    comparison: str = "Source diff unavailable"
    lines: list[ChangeLine] = Field(default_factory=list)


class DeploymentEvidence(BaseModel):
    matches: list[Match]
    status: str


def correlate(events: Iterable[NormalizedEvent], lookup: Lookup | None, hours: int = 24) -> DeploymentEvidence:
    groups: dict[str, list[NormalizedEvent]] = defaultdict(list)
    for event in events:
        if event.severity not in (Severity.ERROR, Severity.CRITICAL):
            continue
        attrs = event.metadata.get("source_attributes")
        service = event.service or (attrs.get("reporting_service") if isinstance(attrs, dict) else None)
        if isinstance(service, str) and service:
            groups[service].append(event)

    matches: list[Match] = []
    for service in sorted(groups):
        errors = sorted(groups[service], key=lambda e: (e.timestamp, e.event_id))
        onset = errors[0].timestamp
        try:
            start = onset - timedelta(hours=hours)
        except OverflowError:
            start = datetime.min.replace(tzinfo=onset.tzinfo)
        deployment = lookup(service, start, onset) if lookup else None
        if not deployment or service not in deployment.services_changed or not start <= deployment.deployed_at < onset:
            continue
        elapsed = (onset - deployment.deployed_at).total_seconds()
        matches.append(
            Match(
                service=service,
                deployment=deployment,
                elapsed_seconds=elapsed,
                reasons=[
                    f"Deployment affected {service}",
                    f"First observed error {elapsed:g}s after deployment (within {hours}h)",
                ],
                errors=[
                    ErrorEvidence(event_id=e.event_id, timestamp=e.timestamp, message=e.message[:1000])
                    for e in errors[:10]
                ],
            )
        )
    return DeploymentEvidence(
        matches=matches, status="Suspected deployment (correlation only)" if matches else "No recent change found"
    )
