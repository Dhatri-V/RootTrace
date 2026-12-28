from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from urllib.parse import urlsplit

from _common import (
    LAB_ROOT,
    MAX_DURATION_SECONDS,
    SERVICE_PORTS,
    parse_duration,
    parse_port,
    port_is_available,
    resolve_lab_database,
    service_healthcheck,
)

SERVICE_MODULES = {
    "gateway": "gateway.app:app",
    "orders": "orders.app:app",
    "inventory": "inventory.app:app",
}
DEFAULT_DATABASE = str(LAB_ROOT / "data" / "microservices_lab.sqlite3")


def _local_service_url(value: str, variable_name: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.hostname not in {"127.0.0.1", "localhost"}
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(f"{variable_name} must be an HTTP URL on localhost")
    if parsed.port is None or not 1024 <= parsed.port <= 65535:
        raise ValueError(f"{variable_name} must include a local port from 1024 to 65535")
    return value.rstrip("/")


def _service_environment(service: str, database_path: str) -> dict[str, str]:
    environment = os.environ.copy()
    environment["SERVICE_NAME"] = service
    current_pythonpath = environment.get("PYTHONPATH", "")
    environment["PYTHONPATH"] = os.pathsep.join(
        value for value in (str(LAB_ROOT), current_pythonpath) if value
    )

    if service in {"orders", "inventory"}:
        path = resolve_lab_database(database_path, must_exist=False)
        environment["DATABASE_PATH"] = str(path)
    if service == "gateway":
        environment["ORDERS_URL"] = _local_service_url(
            environment.get("ORDERS_URL", "http://127.0.0.1:8001"),
            "ORDERS_URL",
        )
    elif service == "orders":
        environment["INVENTORY_URL"] = _local_service_url(
            environment.get("INVENTORY_URL", "http://127.0.0.1:8002"),
            "INVENTORY_URL",
        )
    return environment


def _stop_owned_process(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except KeyboardInterrupt:
        process.kill()
        process.wait(timeout=5)
        raise
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=5)
    except KeyboardInterrupt:
        process.kill()
        process.wait(timeout=5)
        raise


def _start_service(
    service: str,
    port: int,
    environment: dict[str, str],
) -> subprocess.Popen[bytes]:
    if not port_is_available(port):
        raise RuntimeError(
            f"127.0.0.1:{port} is already in use; refusing to interact with that process"
        )
    command = [
        sys.executable,
        "-m",
        "uvicorn",
        SERVICE_MODULES[service],
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--no-access-log",
        "--log-level",
        "critical",
    ]
    log_dir = LAB_ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = (log_dir / f"{service}.jsonl").open("a", encoding="utf-8")
    try:
        process = subprocess.Popen(
            command,
            cwd=LAB_ROOT,
            env=environment,
            stdout=log_file,
            stderr=subprocess.STDOUT,
        )
    finally:
        log_file.close()

    deadline = time.monotonic() + 15
    try:
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError(f"{service} exited before becoming healthy")
            if service_healthcheck(service, port):
                return process
            time.sleep(0.2)
        raise RuntimeError(f"{service} did not become healthy on port {port}")
    except BaseException:
        _stop_owned_process(process)
        raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Temporarily stop and safely restart a lab service managed by this script."
    )
    parser.add_argument("--service", choices=SERVICE_MODULES, required=True)
    parser.add_argument(
        "--port",
        type=parse_port,
        required=True,
        help="localhost port to bind for the script-managed service",
    )
    parser.add_argument(
        "--database-path",
        default=os.environ.get("DATABASE_PATH", DEFAULT_DATABASE),
        help="lab SQLite file for Orders/Inventory (default: the lab database)",
    )
    parser.add_argument(
        "--duration",
        type=parse_duration,
        default=15,
        help=f"unavailable duration in seconds (1-{MAX_DURATION_SECONDS}, default: 15)",
    )
    parser.add_argument("--apply", action="store_true", help="perform the fault; otherwise dry-run")
    return parser


def main() -> int:
    parser = _parser()
    args = parser.parse_args()
    expected_port = SERVICE_PORTS[args.service]
    if args.port != expected_port:
        parser.error(
            f"--port {args.port} does not match the {args.service} service port "
            f"{expected_port}"
        )
    try:
        environment = _service_environment(args.service, args.database_path)
    except ValueError as error:
        print(f"Invalid service configuration: {error}", file=sys.stderr)
        return 2

    if not args.apply:
        print(
            f"Dry run: would start the script-managed {args.service} service on "
            f"127.0.0.1:{args.port}, stop it for {args.duration}s, then restart it. "
            "The restored service would remain running."
        )
        print("No process was started or stopped. Add --apply to perform this fault.")
        return 0

    try:
        print(
            f"Starting the script-managed {args.service} service on 127.0.0.1:{args.port}.",
            file=sys.stderr,
            flush=True,
        )
        process = _start_service(args.service, args.port, environment)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Could not start service safely: {error}", file=sys.stderr)
        return 1

    interrupted = False
    fault_started = False
    try:
        try:
            _stop_owned_process(process)
            fault_started = True
            print(
                f"Fault active: {args.service} on 127.0.0.1:{args.port} is unavailable "
                f"for up to {args.duration}s. The script will restart its own process in cleanup.",
                file=sys.stderr,
                flush=True,
            )
            time.sleep(args.duration)
        except KeyboardInterrupt:
            interrupted = True
            print("Interrupted; restoring service availability now.", file=sys.stderr, flush=True)
    finally:
        if not fault_started:
            _stop_owned_process(process)
        try:
            restored = _start_service(args.service, args.port, environment)
        except (OSError, RuntimeError, ValueError) as error:
            print(f"Service restoration failed: {error}", file=sys.stderr)
            return 1
        print(
            f"Service restored and healthy on 127.0.0.1:{args.port} "
            f"(PID {restored.pid}). It remains running after this script exits.",
            file=sys.stderr,
            flush=True,
        )

    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
