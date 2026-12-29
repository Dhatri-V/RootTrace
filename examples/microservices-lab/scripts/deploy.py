"""Deploy a commit of the shop app on this machine, record every change, and roll back with one command."""

from __future__ import annotations

import argparse
import io
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import time
import urllib.request
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

LAB = Path(__file__).resolve().parents[1]
STATE = LAB / ".deploy"
APP = STATE / "app"
RECORDS = STATE / "changes.jsonl"
PIDS = STATE / "pids.json"
SERVICES = {"inventory": 8002, "orders": 8001, "gateway": 8080}  # start order: each needs the one before it
KEPT = {"data", "logs"}  # the orders database and the logs outlive every deployment
Record = dict[str, Any]


class DeployError(RuntimeError):
    """A deployment problem with a message for the person running the command."""


def _git(*args: str) -> bytes:
    # Git sets GIT_DIR and similar inside hooks; without this it could read another repository.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    result = subprocess.run(["git", *args], cwd=LAB, env=env, capture_output=True, check=False)
    if result.returncode:
        raise DeployError(result.stderr.decode(errors="replace").strip() or f"git {args[0]} failed")
    return result.stdout


def records() -> list[Record]:
    if not RECORDS.exists():
        return []
    return [json.loads(line) for line in RECORDS.read_text(encoding="utf-8").splitlines() if line.strip()]


def rollback_target(history: list[Record]) -> Record:
    """Return the newest working version below the current one, never a version that was already rolled back."""
    versions: list[Record] = []
    for record in history:
        if record["action"] == "rollback":
            restored = [item["version"] for item in versions].index(record["restored_version"])
            del versions[restored + 1:]
            versions[restored] = {**versions[restored], "healthy": record["healthy"]}
        else:
            versions.append(record)
    for candidate in reversed(versions[:-1]):
        if candidate["healthy"] and candidate["commit"] != versions[-1]["commit"]:
            return candidate
    raise DeployError("There is no earlier working version to roll back to.")


def _changes(previous: str | None, commit: str) -> tuple[list[str], list[str]]:
    """Return the changed files and the services they affect; shared files affect every service."""
    if previous is None:
        return [], list(SERVICES)
    output = _git("diff", "--name-only", "--relative", "-z", previous, commit, "--", ".").decode()
    files = [name for name in output.split("\0") if name]
    shared = any(name.startswith("common/") or name in {"init.sql", "requirements.txt"} for name in files)
    return files, [name for name in SERVICES if shared or any(file.startswith(f"{name}/") for file in files)]


def _command_line(pid: int) -> str:
    if os.name == "nt":
        query = f'(Get-CimInstance Win32_Process -Filter "ProcessId={pid}").CommandLine'
        command = ["powershell", "-NoProfile", "-Command", query]
    else:
        command = ["ps", "-ww", "-p", str(pid), "-o", "command="]
    return subprocess.run(command, capture_output=True, text=True, check=False).stdout


def _is_ours(name: str, pid: int, port: int | None = None) -> bool:
    # Process IDs are reused, so check what is running before stopping it.
    command = _command_line(pid)
    return f"{name}.app:app" in command and str(APP) in command and (port is None or f"--port {port} " in command)


def stop() -> None:
    pids: dict[str, int] = json.loads(PIDS.read_text(encoding="utf-8")) if PIDS.exists() else {}
    for name, pid in reversed(pids.items()):
        if not _is_ours(name, pid):
            continue
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue  # it exited by itself
        deadline = time.monotonic() + 10
        while _is_ours(name, pid):
            if time.monotonic() > deadline:
                raise DeployError(f"{name} (process {pid}) did not stop.")
            time.sleep(0.1)
    PIDS.unlink(missing_ok=True)


def _in_use(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(2)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _ready(port: int, instance: str) -> bool:
    """True when this exact start of the service answers, not another program on the same port."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/readyz", timeout=5) as response:
            return bool(response.status == 200 and response.headers.get("X-Shop-Instance") == instance)
    except OSError:
        return False


def _save_pids(pids: dict[str, int]) -> None:
    incoming = PIDS.with_suffix(".tmp")
    incoming.write_text(json.dumps(pids), encoding="utf-8")
    incoming.replace(PIDS)  # a failed write must not lose the processes already recorded


def _start(ports: dict[str, int]) -> bool:
    (APP / "data").mkdir(parents=True, exist_ok=True)
    (APP / "logs").mkdir(exist_ok=True)
    env = {
        **os.environ,
        "DATABASE_PATH": str(APP / "data" / "shop.sqlite3"),
        "INVENTORY_URL": f"http://127.0.0.1:{ports['inventory']}",
        "ORDERS_URL": f"http://127.0.0.1:{ports['orders']}",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    pids: dict[str, int] = {}
    instance = uuid4().hex
    for name, port in ports.items():
        # Only the gateway may be opened to other machines, and only where the server asks for it.
        host = os.environ.get("SHOP_GATEWAY_HOST", "127.0.0.1") if name == "gateway" else "127.0.0.1"
        command = [sys.executable, "-m", "uvicorn", f"{name}.app:app", "--app-dir", str(APP), "--host", host]
        with (APP / "logs" / f"{name}.jsonl").open("ab") as out, (APP / "logs" / f"{name}.err").open("ab") as err:
            process = subprocess.Popen(
                [*command, "--port", str(port), "--no-access-log", "--log-level", "critical",
                 "--header", f"X-Shop-Instance:{instance}"],
                cwd=APP, env={**env, "SERVICE_NAME": name}, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                start_new_session=True,
            )
        pids[name] = process.pid
        try:
            _save_pids(pids)
        except OSError as error:
            process.terminate()
            process.wait(timeout=10)
            raise DeployError(f"Could not record the {name} process, so it was stopped: {error}") from error
        deadline = time.monotonic() + 15
        while not _ready(port, instance):
            if process.poll() is not None or time.monotonic() > deadline:
                return False
            time.sleep(0.2)
    return True


def _unpack(commit: str) -> Path:
    incoming = STATE / "incoming"
    shutil.rmtree(incoming, ignore_errors=True)
    # Run from the lab folder, git archives only that folder.
    with tarfile.open(fileobj=io.BytesIO(_git("archive", "--format=tar", commit))) as archive:
        archive.extractall(incoming, filter="data")
    if not all((incoming / name / "app.py").is_file() for name in SERVICES):
        raise DeployError(f"Commit {commit[:7]} does not contain the shop app.")
    return incoming


def _swap_code(incoming: Path) -> None:
    APP.mkdir(parents=True, exist_ok=True)
    for old in APP.iterdir():
        if old.name in KEPT:
            continue
        if old.is_junction():
            old.rmdir()  # Remove the Windows junction, never its target.
        elif old.is_dir() and not old.is_symlink():
            shutil.rmtree(old)
        else:
            old.unlink()
    for new in incoming.iterdir():
        if new.name not in KEPT:
            shutil.move(new, APP / new.name)
    shutil.rmtree(incoming)


def _release(commit: str, ports: dict[str, int], history: list[Record], extra: Record) -> Record:
    running = json.loads(PIDS.read_text(encoding="utf-8")) if PIDS.exists() else {}
    for name, port in ports.items():
        if not (name in running and _is_ours(name, running[name], port)) and _in_use(port):
            raise DeployError(f"Port {port} is used by something else. Stop it, or use --port-offset.")
    previous = history[-1]["commit"] if history else None
    files, services = _changes(previous, commit)
    # The lab runs without the backend virtualenv. Use only the shared stdlib helper.
    diff = ""
    if previous and files:
        sys.path.insert(0, str(LAB.parents[1] / "backend" / "src" / "cloudrca_backend"))
        try:
            from roottrace_diff import capture
            diff = capture(LAB, previous, commit, files)
        finally:
            sys.path.pop(0)
    record: Record = {
        "service": LAB.name,
        "version": f"v{len(history) + 1}",
        "commit": commit,
        "author": _git("log", "-1", "--format=%an", commit).decode().strip(),
        "summary": _git("log", "-1", "--format=%s", commit).decode().strip(),
        "deployed_at": "",
        "files_changed": files,
        "diff": diff,
        "services_changed": services,
        "previous_commit": previous,
        **extra,
        "healthy": False,
    }
    # Everything that can fail without touching the running shop happens before this point.
    incoming = _unpack(commit)
    record["deployed_at"] = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    stop()
    try:
        _swap_code(incoming)
        record["healthy"] = _start(ports)
    except (OSError, DeployError) as error:
        print(error, file=sys.stderr)
    finally:
        # Even an interrupted switch is recorded, so that rollback knows the previous version is gone.
        with RECORDS.open("a", encoding="utf-8") as file:
            file.write(json.dumps(record) + "\n")
    return record


@contextmanager
def _lock() -> Iterator[None]:
    STATE.mkdir(exist_ok=True)
    path = STATE / "lock"
    try:
        path.open("x").close()
    except FileExistsError:
        raise DeployError(f"Another deployment is running. If it is not, delete {path}.") from None
    try:
        yield
    finally:
        path.unlink(missing_ok=True)


def deploy(ref: str, ports: dict[str, int]) -> Record:
    commit = _git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}").decode().strip()
    with _lock():
        return _release(commit, ports, records(), {"action": "deploy"})


def rollback(ports: dict[str, int], expected: str | None = None) -> Record:
    with _lock():
        history = records()
        if expected and (not history or history[-1]["commit"] != expected):
            raise DeployError("A different commit is running now, so nothing was rolled back.")
        target = rollback_target(history)
        extra = {
            "action": "rollback",
            "restored_version": target["version"],
            "rolled_back_version": history[-1]["version"],
        }
        return _release(target["commit"], ports, history, extra)


def _print(record: Record) -> None:
    """Leave the diff in changes.jsonl: AWS cuts long output, and RootTrace's rollback must read every record."""
    print(json.dumps({name: value for name, value in record.items() if name != "diff"}))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port-offset", type=int, default=0, help="add this to every port, to run beside another shop")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("deploy", help="run a commit").add_argument("ref", nargs="?", default="HEAD")
    commands.add_parser("rollback", help="return to the previous working version").add_argument(
        "expected", nargs="?", help="full commit that must be running, or nothing is changed"
    )
    commands.add_parser("history", help="print every change record")
    commands.add_parser("stop", help="stop the shop and keep its data")
    args = parser.parse_args()
    # Exit through the deployment record and lock cleanup on a graceful interruption.
    signal.signal(signal.SIGTERM, lambda signum, _frame: sys.exit(128 + signum))
    if os.name == "nt":
        signal.signal(signal.SIGBREAK, lambda signum, _frame: sys.exit(128 + signum))
    ports = {name: port + args.port_offset for name, port in SERVICES.items()}
    try:
        if args.command == "history":
            for item in records():
                _print(item)
            return 0
        if args.command == "stop":
            with _lock():
                stop()
            return 0
        record = deploy(args.ref, ports) if args.command == "deploy" else rollback(ports, args.expected)
    except DeployError as error:
        print(error, file=sys.stderr)
        return 1
    _print(record)
    if not record["healthy"]:
        print(f"{record['version']} did not start; see {APP / 'logs'}. Run rollback to restore the shop.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
