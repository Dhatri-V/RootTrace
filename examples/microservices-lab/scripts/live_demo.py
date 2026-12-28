"""One-command live demo: run the lab with steady orders, press Enter to break it, and let RootTrace notice."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

LAB = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(LAB))
from scripts.watch_live import watch  # noqa: E402

SERVICES = {"inventory": 8002, "orders": 8001, "gateway": 8080}
ORDER = b'{"sku":"widget-1","quantity":1}'


def _status(url: str, body: bytes | None = None) -> int:
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            return int(response.status)
    except urllib.error.HTTPError as error:
        return error.code
    except OSError:
        return 0


def _send_orders(stop: threading.Event) -> None:
    previous = None
    while not stop.wait(1):
        status = _status("http://127.0.0.1:8080/orders", ORDER)
        if status != previous:
            print("Orders are working." if status == 201 else f"ORDERS ARE FAILING (status {status}).", flush=True)
            previous = status


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api", default="http://localhost:8000", help="RootTrace address")
    parser.add_argument("--break-after", type=float, help="break the app after this many seconds, without pressing Enter")
    args = parser.parse_args()
    api = args.api.rstrip("/")
    if _status(f"{api}/healthz") != 200:
        print(f"RootTrace is not running at {api}. Start it first.", file=sys.stderr)
        return 1
    busy = [port for port in SERVICES.values() if _status(f"http://127.0.0.1:{port}/healthz")]
    if busy:
        print(f"Something is already running on port {busy[0]}. Stop it first.", file=sys.stderr)
        return 1

    run = datetime.now(UTC).strftime("live-%Y%m%dT%H%M%SZ")
    logs = LAB / "logs" / run
    logs.mkdir(parents=True)
    (LAB / "data").mkdir(exist_ok=True)
    env = {
        **os.environ, "DATABASE_PATH": str(LAB / "data" / f"{run}.sqlite3"),
        "DATABASE_POOL_FAULTS_ENABLED": "true", "DATABASE_POOL_SIZE": "5", "DATABASE_POOL_ACQUIRE_TIMEOUT": "1",
    }
    processes: list[subprocess.Popen[bytes]] = []
    stop = threading.Event()
    try:
        for name, port in SERVICES.items():
            command = [sys.executable, "-m", "uvicorn", f"{name}.app:app", "--host", "127.0.0.1", "--port", str(port)]
            with (logs / f"{name}.jsonl").open("wb") as out, (logs / f"{name}.err").open("wb") as err:
                processes.append(subprocess.Popen(
                    [*command, "--no-access-log", "--log-level", "critical"],
                    cwd=LAB, env={**env, "SERVICE_NAME": name}, stdout=out, stderr=err,
                ))
            deadline = time.monotonic() + 15
            while _status(f"http://127.0.0.1:{port}/healthz") != 200:
                if time.monotonic() > deadline or processes[-1].poll() is not None:
                    print(f"{name} did not start; see {logs / f'{name}.err'}", file=sys.stderr)
                    return 1
                time.sleep(0.2)
        threading.Thread(target=_send_orders, args=(stop,), daemon=True).start()
        if args.break_after is None:
            input("The shop is running. Press Enter to break it: ")
        else:
            time.sleep(args.break_after)
        print("Breaking it: all database connections of the orders service are now taken for 20 seconds.", flush=True)
        fault = [sys.executable, "scripts/faults/database_exhaustion.py", "--service", "orders", "--duration", "20", "--apply"]
        processes.append(subprocess.Popen(fault, cwd=LAB, stdout=subprocess.DEVNULL))
        watch([logs / f"{name}.jsonl" for name in SERVICES], api, errors=3, settle=10, cooldown=0, once=True)
        processes[-1].wait(timeout=60)  # let the fault release the connections before the services stop
    except (KeyboardInterrupt, EOFError):
        print("\nStopping.")
    finally:
        stop.set()
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait(timeout=10)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
