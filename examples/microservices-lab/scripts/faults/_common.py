from __future__ import annotations

import argparse
import json
import socket
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import urlopen

LAB_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_ROOT = LAB_ROOT.parents[1]
MAX_DURATION_SECONDS = 120
SERVICE_PORTS = {"gateway": 8080, "orders": 8001, "inventory": 8002}
ROOTTRACE_DATABASE = REPOSITORY_ROOT / "data" / "cloudrca.sqlite3"


def parse_duration(value: str) -> int:
    try:
        seconds = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("duration must be an integer number of seconds") from error
    if not 1 <= seconds <= MAX_DURATION_SECONDS:
        raise argparse.ArgumentTypeError(
            f"duration must be between 1 and {MAX_DURATION_SECONDS} seconds"
        )
    return seconds


def parse_port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("port must be an integer") from error
    if not 1024 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1024 and 65535")
    return port


def resolve_lab_database(value: str, *, must_exist: bool) -> Path:
    candidate = Path(value).expanduser()
    if not candidate.is_absolute():
        candidate = LAB_ROOT / candidate
    try:
        path = candidate.resolve(strict=must_exist)
    except OSError as error:
        raise ValueError(f"database path cannot be resolved: {candidate}") from error

    lab_data_root = (LAB_ROOT / "data").resolve(strict=False)
    if path == lab_data_root or lab_data_root not in path.parents:
        raise ValueError(f"database path must be inside the microservices lab data directory: {path}")
    if path == ROOTTRACE_DATABASE.resolve(strict=False):
        raise ValueError("the RootTrace database is not a valid lab target")
    if path.suffix.lower() not in {".db", ".sqlite", ".sqlite3"}:
        raise ValueError("database path must use a .db, .sqlite, or .sqlite3 extension")
    if must_exist and not path.is_file():
        raise ValueError(f"database file does not exist: {path}")
    return path


def port_is_available(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


def service_healthcheck(service: str, port: int, *, timeout: float = 1.0) -> bool:
    try:
        with urlopen(f"http://127.0.0.1:{port}/healthz", timeout=timeout) as response:
            if response.status != 200:
                return False
            payload = json.loads(response.read())
    except (HTTPError, URLError, TimeoutError, OSError, json.JSONDecodeError):
        return False
    return isinstance(payload, dict) and payload.get("service") == service
