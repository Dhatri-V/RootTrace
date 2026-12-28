"""Undo a bad shop deployment after an engineer approves it, and prove with test orders that the shop recovered.

Every rule here is fixed code. Nothing the AI wrote is ever run: the only commands are the configured deploy tool with
``history``, or ``rollback`` and the approved commit from its own records.
"""

from __future__ import annotations

import json
import re
import shlex
import subprocess
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .redaction import redact_text

MIN_CONFIDENCE = 0.7
RECENT = timedelta(minutes=60)
TEST_ORDERS = 3
TEST_ORDER = json.dumps({"sku": "widget-1", "quantity": 1}).encode()
Record = dict[str, Any]


class RollbackError(RuntimeError):
    """A problem with the deploy tool, described for the engineer."""


@dataclass(frozen=True, slots=True)
class Shop:
    command: tuple[str, ...]
    url: str

    def run(self, *action: str, timeout: float) -> list[Record]:
        """Run the deploy tool and return the change records it prints."""
        try:
            result = subprocess.run([*self.command, *action], capture_output=True, text=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as error:
            raise RollbackError(f"The deploy tool did not finish ({type(error).__name__}).") from None
        if result.returncode:
            lines = [line for line in result.stderr.splitlines() if line.strip()]
            raise RollbackError(redact_text(lines[-1])[:300] if lines else "The deploy tool failed.")
        try:
            records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        except ValueError:  # cut-off output must never pass for the full history
            raise RollbackError("The deploy tool returned unreadable change records.") from None
        needed = {"version", "commit", "action", "healthy", "deployed_at", "services_changed"}
        if not all(isinstance(record, dict) and needed <= record.keys() and _well_formed(record) for record in records):
            raise RollbackError("The deploy tool returned incomplete change records.")
        return records

    def test_orders(self) -> list[int]:
        """Place real test orders and return their status codes; 0 means no answer."""
        return [self._order() for _ in range(TEST_ORDERS)]

    def _order(self) -> int:
        request = urllib.request.Request(
            f"{self.url}/orders", data=TEST_ORDER, headers={"Content-Type": "application/json"}, method="POST"
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                return int(response.status)
        except urllib.error.HTTPError as error:
            return error.code
        except OSError:
            return 0


def _well_formed(record: Record) -> bool:
    services = record["services_changed"]
    try:
        return (
            isinstance(services, list) and all(isinstance(name, str) for name in services)
            and re.fullmatch(r"[0-9a-f]{40}", record["commit"]) is not None
            and _time(record["deployed_at"]).tzinfo is not None
        )
    except (TypeError, ValueError):
        return False


def load_shop(environ: Mapping[str, str]) -> Shop | None:
    """Rollback stays off unless the server names both the deploy tool and the shop."""
    command, url = environ.get("CLOUDRCA_SHOP_DEPLOY_COMMAND", "").strip(), environ.get("CLOUDRCA_SHOP_URL", "").strip()
    if not command and not url:
        return None
    if not command or not url.startswith(("http://", "https://")):
        raise ValueError("Set both CLOUDRCA_SHOP_DEPLOY_COMMAND and CLOUDRCA_SHOP_URL (http or https), or neither.")
    return Shop(tuple(shlex.split(command)), url.rstrip("/"))


def _check(name: str, passed: bool, detail: str) -> dict[str, object]:
    return {"name": name, "passed": passed, "detail": detail}


def _time(value: object) -> datetime:
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _active(history: Sequence[Record]) -> list[Record]:
    """The versions a rollback can still reach, by the same rules as ``rollback_target`` in the shop's deploy tool."""
    versions: list[Record] = []
    for record in history:
        names = [item["version"] for item in versions]
        if record["action"] == "rollback" and record.get("restored_version") in names:
            restored = names.index(record["restored_version"])
            del versions[restored + 1:]
            versions[restored] = {**versions[restored], "healthy": record["healthy"]}
        else:
            versions.append(record)
    return versions


def _errors(events: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return [item for item in events if (item.get("metadata") or {}).get("record_kind") == "app.error"]


def plan(
    report: Mapping[str, Any], events: Sequence[Mapping[str, Any]], history: Sequence[Record],
    logs: Sequence[Mapping[str, Any]] = (),
) -> dict[str, object]:
    """Decide with fixed rules whether undoing the latest deployment is a safe answer to this incident.

    ``logs`` is everything analyzed with the incident; an error seen there before the deployment is not new.
    """
    if not history:
        return {"safe": False, "change": None, "checks": [_check("Recent deployment", False, "No deployment is recorded.")]}
    latest = history[-1]
    deployed, changed = _time(latest["deployed_at"]), set(latest["services_changed"])
    score = float((report.get("confidence") or {}).get("score") or 0)
    component = (report.get("root_cause_component") or {}).get("component_id")
    known = {item["message"] for item in _errors([*events, *logs]) if _time(item["timestamp"]) < deployed}
    # Only errors that first appeared after the deployment can be blamed on it.
    new = [item for item in _errors(events) if _time(item["timestamp"]) >= deployed and item["message"] not in known]
    linked = [item for item in new if component in changed or item.get("service") in changed]
    began = min((_time(item["timestamp"]) for item in linked), default=None)
    recent = latest["action"] == "deploy" and began is not None and began - deployed <= RECENT
    active = _active(history)
    working = [item for item in active[:-1] if item["healthy"] and item["commit"] != active[-1]["commit"]]
    names = ", ".join(sorted(changed)) or "no service"
    checks = [
        _check("Strong evidence", score >= MIN_CONFIDENCE, f"Confidence is {score:g}; at least {MIN_CONFIDENCE:g} is needed."),
        _check(
            "Recent deployment", recent,
            f"{latest['version']} was a rollback, so there is nothing new to undo." if latest["action"] != "deploy"
            else "No new error began after the latest deployment." if began is None
            else f"The failure began {round((began - deployed).total_seconds() / 60)} minutes after {latest['version']} was deployed.",
        ),
        _check(
            "Deployment matches the failure", bool(linked),
            f"{latest['version']} changed {names}. The report blames {component or 'no component'}.",
        ),
        _check(
            "Earlier working version", bool(working),
            "The shop can return to an earlier version." if working else "There is no earlier working version.",
        ),
    ]
    change = {name: latest.get(name) for name in ("version", "commit", "author", "summary", "deployed_at", "files_changed")}
    return {"safe": all(item["passed"] for item in checks), "change": change, "checks": checks}


def carry_out(
    shop: Shop, report: Mapping[str, Any], events: Sequence[Mapping[str, Any]], approved_version: str,
    logs: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, dict[str, object]]:
    """Check again, roll back once, and test the shop. Returns the final state and what was observed."""
    detail: dict[str, object] = {}
    changed = False
    try:
        history = shop.run("history", timeout=60)
        decision = plan(report, events, history, logs)
        detail.update(decision)
        if not decision["safe"]:
            return "blocked", {**detail, "message": "The safety check did not pass. Nothing was changed."}
        if history[-1]["version"] != approved_version:
            return "blocked", {**detail, "message": "A newer version was deployed after the approval. Nothing was changed."}
        before = detail["orders_before"] = shop.test_orders()
        if not any(code == 0 or code >= 500 for code in before):
            return "blocked", {**detail, "message": "Test orders are not failing now, so a rollback is not needed. Nothing was changed."}
        changed = True
        # The tool compares the commit again under its own lock, so a deployment in between is never undone by mistake.
        restored = shop.run("rollback", history[-1]["commit"], timeout=420)[-1]
        detail["restored"] = {name: restored.get(name) for name in ("version", "commit", "restored_version", "healthy")}
        after = detail["orders_after"] = shop.test_orders()
    except (RollbackError, IndexError) as error:
        message = str(error) if isinstance(error, RollbackError) else "The deploy tool did not report what it restored."
        if not changed:
            return "blocked", {**detail, "message": f"{message} Nothing was changed."}
        return "not_recovered", {**detail, "message": f"{message} Check the shop now."}
    # Compared by commit: the same commit deployed again is still the code the engineer approved undoing.
    if restored.get("previous_commit") != history[-1]["commit"]:
        return "not_recovered", {**detail, "message": "A different commit was rolled back. An engineer must check the shop."}
    if restored["healthy"] and all(code == 201 for code in after):
        return "recovered", {**detail, "message": "The rollback worked and every test order was saved."}
    return "not_recovered", {**detail, "message": "The rollback ran, but test orders still fail. An engineer must check the shop."}
