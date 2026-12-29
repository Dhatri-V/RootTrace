import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from scripts import deploy

LAB = Path(__file__).resolve().parents[1]
CODE = ("common", "gateway", "orders", "inventory", "scripts", "init.sql", ".gitignore")


def version(number: int, commit: str, healthy: bool = True, **extra: Any) -> dict[str, Any]:
    return {"version": f"v{number}", "commit": commit, "healthy": healthy, "action": "deploy", **extra}


def test_rollback_skips_broken_and_already_rolled_back_versions() -> None:
    history = [version(1, "a"), version(2, "b", healthy=False), version(3, "c")]
    assert deploy.rollback_target(history)["version"] == "v1"

    history = [version(1, "a"), version(2, "b"), version(3, "c")]
    history.append(version(4, "b", action="rollback", restored_version="v2"))
    assert deploy.rollback_target(history)["version"] == "v1", "must not return to v3, which was rolled back"

    history.append(version(5, "a", action="rollback", restored_version="v1"))
    with pytest.raises(deploy.DeployError, match="no earlier working version"):
        deploy.rollback_target(history)


def test_rollback_refuses_when_another_commit_is_running(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(deploy, "STATE", tmp_path)
    monkeypatch.setattr(deploy, "records", lambda: [version(1, "a"), version(2, "b"), version(3, "c")])
    monkeypatch.setattr(deploy, "_release", lambda commit, *_: {"commit": commit})
    with pytest.raises(deploy.DeployError, match="different commit"):
        deploy.rollback({}, "b")
    assert deploy.rollback({}, "c") == {"commit": "b"}


def test_redeploying_the_same_commit_is_not_a_rollback_target() -> None:
    with pytest.raises(deploy.DeployError):
        deploy.rollback_target([version(1, "a"), version(2, "a")])


def free_offset() -> int:
    for offset in range(20000, 40000, 100):
        try:
            for port in deploy.SERVICES.values():
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", port + offset))
            return offset
        except OSError:
            continue
    raise RuntimeError("no free ports")


def test_a_port_that_is_open_but_silent_counts_as_in_use() -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert deploy._in_use(port)
    assert not deploy._in_use(port)


def test_git_settings_from_the_caller_are_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "another-repository"))
    assert deploy._git("rev-parse", "HEAD")


def test_stop_continues_when_a_service_has_just_exited(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    pids = tmp_path / "pids.json"
    monkeypatch.setattr(deploy, "PIDS", pids)
    monkeypatch.setattr(deploy, "_is_ours", lambda _name, _pid: True)

    def already_gone(_pid: int, _signal: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(deploy.os, "kill", already_gone)
    deploy._save_pids({"orders": 1, "gateway": 2})
    deploy.stop()
    assert not pids.exists()


def test_a_service_on_other_ports_does_not_own_the_requested_port(monkeypatch: pytest.MonkeyPatch) -> None:
    command = f"python -m uvicorn orders.app:app --app-dir {deploy.APP} --port 8001 --no-access-log"
    monkeypatch.setattr(deploy, "_command_line", lambda _pid: command)
    assert deploy._is_ours("orders", 1) and deploy._is_ours("orders", 1, 8001)
    assert not deploy._is_ours("orders", 1, 8101)


def test_a_crashed_start_is_recorded_and_saved_data_is_kept(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    app = tmp_path / "app"
    for name, path in {"STATE": tmp_path, "APP": app, "RECORDS": tmp_path / "changes.jsonl", "PIDS": tmp_path / "pids.json"}.items():
        monkeypatch.setattr(deploy, name, path)
    (app / "data").mkdir(parents=True)
    (app / "data" / "shop.sqlite3").write_text("orders", encoding="utf-8")
    alias = app / "order-data"
    try:
        alias.symlink_to(app / "data", target_is_directory=True)
    except OSError as error:
        if os.name != "nt" or error.winerror != 1314:
            raise
        # NTFS directory junctions need no symbolic-link privilege.
        import _winapi

        _winapi.CreateJunction(str(app / "data"), str(alias))
        assert alias.is_junction()
    assert alias.samefile(app / "data")
    good = version(1, "a" * 40)
    (tmp_path / "changes.jsonl").write_text(json.dumps(good) + "\n", encoding="utf-8")
    monkeypatch.setattr(deploy, "_changes", lambda _previous, _commit: ([], []))

    def cannot_start(_ports: dict[str, int]) -> bool:
        raise OSError("no more processes")

    monkeypatch.setattr(deploy, "_start", cannot_start)
    assert deploy.deploy("HEAD", {})["healthy"] is False
    assert deploy.rollback_target(deploy.records()) == good
    assert not os.path.lexists(alias)
    assert (app / "data" / "shop.sqlite3").read_text(encoding="utf-8") == "orders"


def test_bad_deployment_is_recorded_and_rolled_back_without_losing_orders(tmp_path: Path) -> None:
    lab = tmp_path / "repo" / "examples" / "shop"
    lab.mkdir(parents=True)
    helper = Path("backend/src/cloudrca_backend/roottrace_diff.py")
    (lab.parents[1] / helper).parent.mkdir(parents=True)
    shutil.copy(LAB.parents[1] / helper, lab.parents[1] / helper)
    redaction = helper.with_name("redaction.py")
    shutil.copy(LAB.parents[1] / redaction, lab.parents[1] / redaction)
    for name in CODE:
        source = LAB / name
        if source.is_dir():
            shutil.copytree(source, lab / name, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy(source, lab / name)

    def git(*args: str) -> str:
        identity = ["-c", "user.name=Test Author", "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false"]
        return subprocess.run(["git", *identity, *args], cwd=lab, check=True, capture_output=True, text=True).stdout.strip()

    def commit(message: str) -> str:
        git("add", "-A")
        git("commit", "-q", "-m", message)
        return git("rev-parse", "HEAD")

    offset = free_offset()

    def run(*args: str) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "scripts/deploy.py", "--port-offset", str(offset), *args]
        return subprocess.run(command, cwd=lab, capture_output=True, text=True, timeout=90)

    def order() -> int:
        url = f"http://127.0.0.1:{deploy.SERVICES['gateway'] + offset}/orders"
        body = b'{"sku":"widget-1","quantity":1}'
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return int(response.status)
        except urllib.error.HTTPError as error:
            return error.code

    def saved_orders() -> int:
        import sqlite3

        connection = sqlite3.connect(lab / ".deploy" / "app" / "data" / "shop.sqlite3")
        try:
            return int(connection.execute("SELECT count(*) FROM orders").fetchone()[0])
        finally:
            connection.close()

    git("init", "-q")
    good = commit("Working shop")
    service = lab / "orders" / "app.py"
    working_code = service.read_text(encoding="utf-8")
    try:
        first = run("deploy")
        assert first.returncode == 0, first.stderr
        assert order() == 201

        service.write_text(working_code.replace("INSERT INTO orders (", "INSERT INTO order_items ("), encoding="utf-8")
        bad = commit("Rename the orders table")
        second = run("deploy")
        assert second.returncode == 0, second.stderr
        record = json.loads(second.stdout)
        assert (record["version"], record["commit"], record["previous_commit"]) == ("v2", bad, good)
        assert (record["author"], record["files_changed"]) == ("Test Author", ["orders/app.py"])
        assert record["services_changed"] == ["orders"]
        # The diff is saved, but not printed: AWS cuts long output, and a rollback has to read every record.
        saved = (lab / ".deploy" / "changes.jsonl").read_text(encoding="utf-8").splitlines()
        assert "INSERT INTO order_items" in json.loads(saved[-1])["diff"]
        assert "diff" not in record and '"diff"' not in run("history").stdout
        assert record["deployed_at"].endswith("Z")
        assert order() == 503

        restored = run("rollback")
        assert restored.returncode == 0, restored.stderr
        record = json.loads(restored.stdout)
        assert (record["action"], record["commit"]) == ("rollback", good)
        assert (record["restored_version"], record["rolled_back_version"]) == ("v1", "v2")
        assert order() == 201
        assert saved_orders() == 2, "the order saved before the bad deployment must survive"

        again = run("rollback")
        assert again.returncode == 1 and "no earlier working version" in again.stderr
        assert order() == 201, "a refused rollback must leave the shop running"

        service.write_text("raise RuntimeError('cannot start')\n", encoding="utf-8")
        commit("Break startup")
        broken = run("deploy")
        assert broken.returncode == 1 and "did not start" in broken.stderr
        assert run("rollback").returncode == 0
        assert order() == 201
        assert saved_orders() == 4
        assert len(run("history").stdout.splitlines()) == 5

        lock = lab / ".deploy" / "lock"
        interrupted = subprocess.Popen(
            [sys.executable, "scripts/deploy.py", "--port-offset", str(offset), "deploy"], cwd=lab,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0,
        )
        deadline = time.monotonic() + 20
        while not lock.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert lock.exists(), "the deployment must own the lock before interruption"
        if os.name == "nt":
            # terminate() uses TerminateProcess and cannot run Python finally blocks.
            interrupted.send_signal(signal.CTRL_BREAK_EVENT)
            expected = 128 + signal.SIGBREAK
        else:
            interrupted.terminate()
            expected = 143
        assert interrupted.wait(timeout=30) == expected
        assert not lock.exists(), "an interrupted deployment must not block the next one"
        assert saved_orders() == 4
    finally:
        stopped = run("stop")
    assert stopped.returncode == 0, stopped.stderr
    with pytest.raises(urllib.error.URLError):
        order()
