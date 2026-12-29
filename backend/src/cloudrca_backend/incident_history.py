"""Incident history for analysis (OLAP): one row per incident, apart from the shop's live orders (OLTP).

Rows are copied from saved incidents, reports and rollbacks. What was not recorded stays empty and is shown as unknown.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Boolean, Column, Connection, Float, Integer, MetaData, Table, Text, case, func, select

Payload = Mapping[str, Any]
RECENT_LIMIT = 50
_ERROR_CLASS = re.compile(r"^(?:\w+\.)*([A-Z]+[a-z]\w*): ")
_CHANGING_VALUES = re.compile(r"\b(?:0x)?[0-9a-f]{8}[0-9a-f-]*\b|\d+(?:\.\d+)?")


def history_table(metadata: MetaData) -> Table:
    return Table(
        "incident_history", metadata,
        Column("incident_key", Text, primary_key=True),  # the same logs analyzed again are still one incident
        Column("artifact_id", Text, nullable=False), Column("source", Text, nullable=False),
        Column("occurred_at", Text, nullable=False), Column("service", Text), Column("layer", Text),
        Column("error", Text), Column("cause", Text), Column("commit_id", Text), Column("fix", Text),
        Column("recovered", Boolean), Column("recovery_seconds", Float),
    )


class HistoryRow(BaseModel):
    artifact_id: str
    occurred_at: str
    service: str | None
    layer: str | None
    error: str | None
    cause: str | None
    commit_id: str | None
    fix: str | None
    recovered: bool | None
    recovery_seconds: float | None


class CauseCount(BaseModel):
    service: str | None
    layer: str | None
    error: str | None
    incidents: int


class FixResult(BaseModel):
    """``recovery_seconds`` is the average over ``timed`` recoveries; the others did not record a time."""

    fix: str
    error: str | None
    tried: int
    recovered: int
    timed: int
    recovery_seconds: float | None


class History(BaseModel):
    incidents: int
    explained: int
    causes: list[CauseCount]
    fixes: list[FixResult]
    recent: list[HistoryRow]


def _time(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def error_name(message: str) -> str:
    """Name an error so that repeats group together: its class and last detail, without changing numbers and IDs."""
    kind, detail = _ERROR_CLASS.match(message), message.rsplit(": ", 1)[-1]
    return _CHANGING_VALUES.sub("#", f"{kind[1]}: {detail}" if kind and detail != kind[1] else detail)[:160]


def build_row(incident: Payload, report: Payload | None, events: Iterable[Payload], rollback: Payload | None) -> dict[str, object]:
    """``rollback`` is a finished attempt: its state, detail and the time it finished, when that was recorded."""
    component = (report or {}).get("root_cause_component") or {}
    service = component.get("component_id")
    errors = [item for item in events if item.get("severity") in {"error", "critical"} and item.get("message")]
    # The failing service names the error; its callers only report that a request failed.
    named = Counter(error_name(str(item["message"])) for item in errors if item.get("service") == service) or Counter(
        error_name(str(item["message"])) for item in errors
    )
    detail: Payload = (rollback or {}).get("detail") or {}
    change = detail.get("change") or {}
    matches = (incident.get("deployment_evidence") or {}).get("matches") or []
    commit = change.get("commit") if rollback else next(
        (item["deployment"]["commit"] for item in matches if item.get("service") == service), None
    )
    recovered = rollback["state"] == "recovered" if rollback else None
    seconds = None
    if rollback and recovered and rollback.get("finished_at") and change.get("deployed_at"):
        began = min((_time(item["timestamp"]) for item in errors if _time(item["timestamp"]) >= _time(change["deployed_at"])), default=None)
        seconds = (_time(rollback["finished_at"]) - began).total_seconds() if began else None
    started = (incident.get("time_window") or {}).get("start") or incident.get("timestamp")
    return {
        # One fixed form, so that sorting the text sorts the times.
        "occurred_at": _time(started).astimezone(UTC).isoformat(timespec="microseconds") if started else "",
        "service": service, "layer": (report or {}).get("root_cause_layer"),
        # Sorted first, so that a tie always gives the same name.
        "error": max(sorted(named), key=named.__getitem__) if named else None,
        "cause": (report or {}).get("probable_root_cause"), "commit_id": commit,
        "fix": "Rollback" if rollback else None, "recovered": recovered, "recovery_seconds": seconds,
    }


def summarize(connection: Connection, table: Table) -> History:
    row, count = table.c, func.count()
    incidents, explained = connection.execute(select(count, func.count(row.cause)).select_from(table)).one()
    causes = connection.execute(
        select(row.service, row.layer, row.error, count.label("incidents")).where(row.cause.is_not(None))
        .group_by(row.service, row.layer, row.error).order_by(count.desc(), row.service, row.error)
    )
    worked = func.sum(case((row.recovered, 1), else_=0), type_=Integer)
    fixes = connection.execute(
        select(
            row.fix, row.error, count.label("tried"), worked.label("recovered"),
            func.count(row.recovery_seconds).label("timed"), func.avg(row.recovery_seconds).label("recovery_seconds"),
        ).where(row.fix.is_not(None)).group_by(row.fix, row.error).order_by(count.desc(), row.fix, row.error)
    )
    recent = connection.execute(select(table).order_by(row.occurred_at.desc(), row.incident_key).limit(RECENT_LIMIT))
    return History(
        incidents=incidents, explained=explained,
        causes=[CauseCount.model_validate(dict(item._mapping)) for item in causes],
        fixes=[FixResult.model_validate(dict(item._mapping)) for item in fixes],
        recent=[HistoryRow.model_validate(dict(item._mapping)) for item in recent],
    )
