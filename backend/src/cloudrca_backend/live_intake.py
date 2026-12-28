"""Live log intake: keep new records from each app and decide when a rise in errors needs an analysis."""

from __future__ import annotations

import hmac
import json
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Column, Engine, Integer, MetaData, Table, Text, delete, func, insert, select

from .contracts import Severity
from .normalization import NormalizationError, SourceRecord, normalize_record
from .redaction import redact
from .settings import SettingsError

MAX_BATCH_BYTES = 1024 * 1024
MAX_BATCH_RECORDS = 500
MIN_KEY_CHARACTERS = 16
ERRORS_TO_START = 3
ERROR_WINDOW = timedelta(seconds=60)
CONTEXT_WINDOW = timedelta(minutes=5)  # logs from before the errors help explain them
COOLDOWN = timedelta(minutes=5)
KEEP_RECORDS = timedelta(hours=24)

metadata = MetaData()
records_table = Table(
    "live_records", metadata,
    Column("app", Text, primary_key=True), Column("fingerprint", Text, primary_key=True),
    Column("received_at", Text, nullable=False, index=True), Column("is_error", Integer, nullable=False),
    Column("record", Text, nullable=False),
)
runs_table = Table("live_runs", metadata, Column("app", Text, primary_key=True), Column("started_at", Text, nullable=False))


def load_intake_keys(environ: Mapping[str, str]) -> dict[str, str]:
    """Read ``CLOUDRCA_INGEST_KEYS=app:key,other-app:key``. No keys means live intake stays closed."""
    keys: dict[str, str] = {}
    for entry in environ.get("CLOUDRCA_INGEST_KEYS", "").split(","):
        if not entry.strip():
            continue
        app, _, key = (part.strip() for part in entry.partition(":"))
        if not app or len(key) < MIN_KEY_CHARACTERS or app in keys or key in keys.values():
            # The entry itself is never shown: it holds a secret.
            raise SettingsError(f"CLOUDRCA_INGEST_KEYS needs app:key pairs with a different key of {MIN_KEY_CHARACTERS}+ characters per app")
        keys[app] = key
    return keys


def app_for_key(keys: Mapping[str, str], given: str | None) -> str | None:
    """Return the app that owns the key, comparing every key in constant time."""
    owner = None
    for app, key in keys.items():
        if hmac.compare_digest(key.encode(), (given or "").encode()):
            owner = app
    return owner


@dataclass(frozen=True, slots=True)
class Received:
    accepted: int
    duplicates: int
    rejected: int


class LiveIntake:
    """Store each app's new records and report when its errors pass the limit."""

    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        # shortcut: one lock covers one API process; use a database lock before running several API copies.
        self.lock = threading.Lock()
        metadata.create_all(engine)

    def receive(self, app: str, records: Sequence[dict[str, Any]], now: datetime) -> Received:
        """Keep readable records that were not received before."""
        rows: dict[str, dict[str, object]] = {}
        duplicates = rejected = 0
        for number, data in enumerate(records, start=1):
            try:
                event, fingerprint = normalize_record(SourceRecord(source_file="live.jsonl", row_number=number, source_format="jsonl", data=data))
            except NormalizationError:
                rejected += 1
                continue
            if fingerprint in rows:
                duplicates += 1
                continue
            rows[fingerprint] = {
                "app": app, "fingerprint": fingerprint, "received_at": now.isoformat(),
                "is_error": int(event.severity in {Severity.ERROR, Severity.CRITICAL}), "record": json.dumps(redact(data), sort_keys=True),
            }
        with self._engine.begin() as connection:
            connection.execute(delete(records_table).where(records_table.c.received_at < (now - KEEP_RECORDS).isoformat()))
            if rows:
                known: set[str] = set(connection.execute(
                    select(records_table.c.fingerprint).where(records_table.c.app == app, records_table.c.fingerprint.in_(rows))
                ).scalars())
                duplicates += len(known)
                new = [row for fingerprint, row in rows.items() if fingerprint not in known]
                if new:
                    connection.execute(insert(records_table), new)
                return Received(len(new), duplicates, rejected)
        return Received(0, duplicates, rejected)

    def due(self, app: str, now: datetime) -> bytes | None:
        """Return the recent records as JSONL when errors passed the limit and no recent analysis covers them."""
        with self._engine.connect() as connection:
            last = connection.execute(select(runs_table.c.started_at).where(runs_table.c.app == app)).scalar()
            if last is not None and now - datetime.fromisoformat(str(last)) < COOLDOWN:
                return None
            errors = connection.execute(select(func.sum(records_table.c.is_error)).where(
                records_table.c.app == app, records_table.c.received_at >= (now - ERROR_WINDOW).isoformat()
            )).scalar()
            if (errors or 0) < ERRORS_TO_START:
                return None
            lines: Sequence[str] = connection.execute(select(records_table.c.record).where(
                records_table.c.app == app, records_table.c.received_at >= (now - CONTEXT_WINDOW).isoformat()
            ).order_by(records_table.c.received_at)).scalars().all()
        return "".join(f"{line}\n" for line in lines).encode()

    def started(self, app: str, now: datetime) -> None:
        with self._engine.begin() as connection:
            connection.execute(delete(runs_table).where(runs_table.c.app == app))
            connection.execute(insert(runs_table).values(app=app, started_at=now.isoformat()))


def utc_now() -> datetime:
    return datetime.now(UTC)
