"""Find earlier incidents that failed the same way. Matches are hints for people, never evidence for a new root cause."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

PROBLEM_SEVERITIES = frozenset({"warning", "error", "critical"})
# Two failures of one app often share a symptom such as "HTTP 503", so at least half of all their errors must match.
MIN_SHARED_SIGNALS = 0.5
_CHANGING_VALUES = re.compile(r"\b(?:0x)?[0-9a-f]{8}[0-9a-f-]*\b|\d+(?:\.\d+)?")

Payload = Mapping[str, Any]


@dataclass(frozen=True, slots=True)
class Match:
    score: float
    layers: tuple[str, ...]
    components: tuple[str, ...]
    signals: tuple[str, ...]


def error_signals(events: Iterable[Payload]) -> dict[str, str]:
    """Map each distinct problem, without its changing numbers and IDs, to one real message."""
    signals: dict[str, str] = {}
    for event in events:
        if event.get("severity") in PROBLEM_SEVERITIES and event.get("message"):
            message = str(event["message"])
            signals.setdefault(_CHANGING_VALUES.sub("#", message.lower()), message)
    return signals


def _components(incident: Payload) -> set[str]:
    return {str(item.get("component_id")) for item in incident.get("affected_components") or []}


def could_match(current: Payload, earlier: Payload) -> bool:
    """Cheap check before loading events: older, on a shared layer and a shared component."""
    return (
        str(earlier.get("timestamp", "")) < str(current.get("timestamp", ""))
        and earlier.get("incident_id") != current.get("incident_id")
        and bool(set(current.get("affected_layers") or []) & set(earlier.get("affected_layers") or []))
        and bool(_components(current) & _components(earlier))
    )


def compare(current: Payload, current_events: Iterable[Payload], earlier: Payload, earlier_events: Iterable[Payload]) -> Match | None:
    """Return why two incidents match, or None when they do not."""
    if not could_match(current, earlier):
        return None
    now, before = error_signals(current_events), error_signals(earlier_events)
    shared = now.keys() & before.keys()
    score = len(shared) / len(now.keys() | before.keys()) if shared else 0.0
    if score < MIN_SHARED_SIGNALS:
        return None
    return Match(
        score=round(score, 2),
        layers=tuple(sorted(set(current["affected_layers"]) & set(earlier["affected_layers"]))),
        components=tuple(sorted(_components(current) & _components(earlier))),
        signals=tuple(now[key] for key in sorted(shared)),
    )
