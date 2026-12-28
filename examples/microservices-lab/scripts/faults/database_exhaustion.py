from __future__ import annotations

import argparse
import json
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from _common import (
    MAX_DURATION_SECONDS,
    SERVICE_PORTS,
    parse_duration,
    service_healthcheck,
)

POOL_SERVICES = {"orders", "inventory"}
POOL_FAULT_PATH = "/_lab/database-pool-faults"


class PoolControlError(RuntimeError):
    def __init__(self, status_code: int, message: str) -> None:
        self.status_code = status_code
        super().__init__(message)


def _control_request(
    service: str,
    method: str,
    fault_id: str | None = None,
    payload: dict[str, object] | None = None,
    *,
    timeout: float = 3.0,
) -> dict[str, object]:
    url = f"http://127.0.0.1:{SERVICE_PORTS[service]}{POOL_FAULT_PATH}"
    if fault_id is not None:
        url = f"{url}/{fault_id}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    request = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=timeout) as response:
            result = json.loads(response.read())
    except HTTPError as error:
        try:
            details = json.loads(error.read()).get("detail", str(error))
        except (json.JSONDecodeError, AttributeError):
            details = str(error)
        raise PoolControlError(error.code, str(details)) from error
    except (URLError, TimeoutError, OSError) as error:
        raise RuntimeError(f"could not contact the {service} pool fault endpoint: {error}") from error
    if not isinstance(result, dict):
        raise RuntimeError("pool fault endpoint returned a non-object response")
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Temporarily occupy every connection in a local service's SQLite pool."
    )
    parser.add_argument("--service", choices=sorted(POOL_SERVICES), required=True)
    parser.add_argument(
        "--duration",
        type=parse_duration,
        default=15,
        help=f"pool exhaustion duration in seconds (1-{MAX_DURATION_SECONDS}, default: 15)",
    )
    parser.add_argument("--apply", action="store_true", help="perform the fault; otherwise dry-run")
    return parser


def _status_text(response: dict[str, object]) -> str:
    status = response.get("status")
    if not isinstance(status, str):
        raise RuntimeError("pool fault endpoint response is missing its status")
    return status


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    if not args.apply:
        print(
            f"Dry run: would occupy every SQLite connection in the {args.service} "
            f"service's pool for {args.duration}s."
        )
        print("No service endpoint was contacted. Add --apply to perform this fault.")
        return 0

    port = SERVICE_PORTS[args.service]
    if not service_healthcheck(args.service, port):
        print(
            f"No healthy {args.service} service found on localhost:{port}.",
            file=sys.stderr,
        )
        return 1

    fault_id = str(uuid4())
    start_requested = False
    interrupted = False
    failure: str | None = None
    cleanup_failure: str | None = None
    acquire_timeout = 3.0
    try:
        start_requested = True
        started = _control_request(
            args.service,
            "POST",
            payload={"fault_id": fault_id, "duration_seconds": args.duration},
        )
        if started.get("fault_id") != fault_id:
            raise RuntimeError("pool fault endpoint returned an unexpected fault ID")
        raw_size = started.get("pool_size")
        raw_timeout = started.get("acquire_timeout_seconds")
        if isinstance(raw_size, bool) or not isinstance(raw_size, int) or raw_size < 1:
            raise RuntimeError("pool fault endpoint returned an invalid pool size")
        if (
            isinstance(raw_timeout, bool)
            or not isinstance(raw_timeout, (int, float))
            or raw_timeout <= 0
        ):
            raise RuntimeError("pool fault endpoint returned an invalid acquisition timeout")
        acquire_timeout = float(raw_timeout)
        startup_deadline = time.monotonic() + acquire_timeout + 3
        while time.monotonic() < startup_deadline:
            state = _control_request(args.service, "GET", fault_id)
            status = _status_text(state)
            if status == "active":
                print(
                    f"Pool exhaustion active: {args.service} on 127.0.0.1:{port} has "
                    f"{raw_size} of {raw_size} connections occupied for up to "
                    f"{args.duration}s. Requests fail after the configured pool-acquisition "
                    "timeout; cleanup releases the connections."
                )
                deadline = time.monotonic() + args.duration
                while time.monotonic() < deadline:
                    time.sleep(min(0.25, deadline - time.monotonic()))
                break
            if status in {"failed", "released", "expired"}:
                details = state.get("error", status)
                raise RuntimeError(f"pool fault did not become active: {details}")
            time.sleep(0.1)
        else:
            raise RuntimeError("timed out waiting for the service pool to become exhausted")
    except KeyboardInterrupt:
        interrupted = True
        print("Interrupted; requesting immediate pool release.")
    except (PoolControlError, OSError, RuntimeError, ValueError) as error:
        failure = str(error)
        print(f"Could not apply database pool fault safely: {failure}", file=sys.stderr)
    finally:
        if start_requested:
            try:
                released = _control_request(
                    args.service,
                    "DELETE",
                    fault_id,
                    timeout=acquire_timeout + 3,
                )
                print(
                    f"Pool fault cleanup complete ({released.get('status', 'released')}); "
                    "service connections are available."
                )
            except PoolControlError as error:
                if error.status_code == 404:
                    print("No active pool lease remained to release.")
                else:
                    cleanup_failure = str(error)
            except (OSError, RuntimeError, ValueError) as error:
                cleanup_failure = str(error)
            if cleanup_failure is not None:
                print(f"Pool fault cleanup failed: {cleanup_failure}", file=sys.stderr)

    if failure is not None or cleanup_failure is not None:
        return 1
    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
