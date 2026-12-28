"""Hide secrets and contact details in log records before they are stored as evidence or shown to an AI model."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

HIDDEN = "***"
_SECRET = r"password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key|authorization|cookie|credentials?"
_SECRET_FIELD = re.compile(rf"(?:{_SECRET}|e-?mail|phone|mobile)$", re.IGNORECASE)
# Evidence is found again by these, so they always stay as they were received.
_KEPT_FIELD = re.compile(r"(?:^|_|\b)id$|ID$|time(?:stamp|Millis)?$|^ts$", re.ASCII)
_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.DOTALL), HIDDEN),
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}", re.IGNORECASE), rf"\1 {HIDDEN}"),
    (re.compile(
        rf"((?:{_SECRET})[\"']?\s*[=:]\s*)(?!(?:Bearer|Basic)\s)(?:\"[^\"]*\"|'[^']*'|[^\s\"',;&)}}\]]+)", re.IGNORECASE
    ), rf"\1{HIDDEN}"),
    (re.compile(r"(://[^\s:/@]+:)[^\s/@]+(?=@)"), rf"\1{HIDDEN}"),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]*"), HIDDEN),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bsk-[\w-]{16,}|\bgh[pousr]_\w{20,}|\bgithub_pat_\w{20,}|\bAIza[\w-]{30,}|\bxox[abprs]-[\w-]{10,}"), HIDDEN),
    (re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), HIDDEN),
    # Only numbers written like a phone number: a plain long number is usually a measurement.
    (re.compile(r"(?<![\w+])\+\d{1,3}[ .-]?(?:\(?\d{2,5}\)?[ .-]?){2,4}\d{0,4}(?!\w)"), HIDDEN),
    (re.compile(r"(?<![\w.-])\(?\d{3}\)?[ .-]\d{3}[ .-]\d{4}(?![\w.-])"), HIDDEN),
    (re.compile(r"((?:phone|mobile|tel|contact)\w*[\"']?\s*[=:]?\s*)\d{10,12}\b", re.IGNORECASE), rf"\1{HIDDEN}"),
)


def redact_text(text: str) -> str:
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    return text


def redact(value: Any) -> Any:
    """Return a copy with secrets hidden. IDs, timestamps and numbers stay unchanged."""
    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        return {key: _field(str(key), item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(item) for item in value]
    return value


def _field(name: str, value: Any) -> Any:
    if _SECRET_FIELD.search(name) and value is not None and not isinstance(value, Mapping):
        return HIDDEN
    return value if _KEPT_FIELD.search(name) and not isinstance(value, (Mapping, list, tuple)) else redact(value)
