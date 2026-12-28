import json
from dataclasses import dataclass
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


class UpstreamUnavailable(RuntimeError):
    """A network failure while calling another lab service."""


@dataclass(frozen=True)
class UpstreamResponse:
    status_code: int
    content: bytes
    content_type: str


def request_upstream(
    url: str,
    *,
    method: str = "GET",
    payload: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 3.0,
) -> UpstreamResponse:
    request_headers = dict(headers or {})
    body = None
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        request_headers["Content-Type"] = "application/json"
    request = Request(url, data=body, headers=request_headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            return UpstreamResponse(
                status_code=response.status,
                content=response.read(),
                content_type=response.headers.get("Content-Type", "application/json"),
            )
    except HTTPError as error:
        return UpstreamResponse(
            status_code=error.code,
            content=error.read(),
            content_type=error.headers.get("Content-Type", "application/json"),
        )
    except (TimeoutError, URLError, OSError) as error:
        # URLError wraps the useful part, such as ConnectionRefusedError when the service is not running.
        reason = error.reason if isinstance(error, URLError) else error
        detail = f"{type(reason).__name__}: {reason}" if isinstance(reason, Exception) else str(reason)
        raise UpstreamUnavailable(f"upstream request failed: {detail}") from error
