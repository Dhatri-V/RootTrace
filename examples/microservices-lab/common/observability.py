import json
import logging
import re
import sys
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import FastAPI, Request
from starlette.responses import Response

request_id_context: ContextVar[str] = ContextVar("request_id", default="-")
_REQUEST_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


class JsonFormatter(logging.Formatter):
    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "service": record.name.split(".", maxsplit=1)[0] if record.name != "root" else self.service_name,
            "level": record.levelname,
            "request_id": request_id_context.get(),
            "event": record.getMessage(),
        }
        entry.update(getattr(record, "event_fields", {}))
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, separators=(",", ":"), ensure_ascii=True)


def configure_logging(service_name: str) -> logging.Logger:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if not any(getattr(handler, "_lab_json_handler", False) for handler in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter(service_name))
        handler._lab_json_handler = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    logger = logging.getLogger(service_name)
    logger.setLevel(logging.INFO)
    logger.propagate = True
    return logger


def install_request_logging(app: FastAPI, service_name: str) -> None:
    logger = logging.getLogger(service_name)

    @app.middleware("http")
    async def log_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        supplied_id = request.headers.get("X-Request-ID", "")
        request_id = supplied_id if _REQUEST_ID_PATTERN.fullmatch(supplied_id) else str(uuid4())
        token = request_id_context.set(request_id)
        try:
            started_at = time.perf_counter()
            response = await call_next(request)
            duration_ms = max((time.perf_counter() - started_at) * 1000, 0.0)
            response.headers["X-Request-ID"] = request_id
            logger.info(
                "http_request_completed",
                extra={
                    "event_fields": {
                        "method": request.method,
                        "path": request.url.path,
                        "status_code": response.status_code,
                        "duration_ms": duration_ms,
                    }
                },
            )
            return response
        except Exception:
            logger.exception(
                "http_request_failed",
                extra={"event_fields": {"method": request.method, "path": request.url.path}},
            )
            raise
        finally:
            request_id_context.reset(token)
