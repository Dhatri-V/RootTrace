"""Runs the real server script against a real Git repository; only the Linux-only commands are replaced."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "aws" / "server.sh"
pytestmark = pytest.mark.skipif(os.name == "nt" or shutil.which("bash") is None, reason="the server runs Linux")


def _git(folder: Path, *args: str) -> str:
    command = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    return subprocess.run(command, cwd=folder, check=True, capture_output=True, text=True).stdout.strip()


def _program(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture
def server(tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    origin, repo = tmp_path / "origin", tmp_path / "repo"
    lab = origin / "examples" / "microservices-lab"
    (lab / "scripts").mkdir(parents=True)
    (lab / "requirements.txt").touch()
    (lab / "scripts" / "deploy.py").write_text(
        "import os, sys; print(*sys.argv[1:], os.environ['SHOP_GATEWAY_HOST'])", encoding="utf-8"
    )
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "add", ".")
    _git(origin, "commit", "-qm", "first")
    _git(tmp_path, "clone", "-q", str(origin), str(repo))
    _program(tmp_path / "bin" / "runuser", 'shift 3; exec "$@"')
    _program(tmp_path / "bin" / "systemd-run", 'while [[ "$1" == --* ]]; do shift; done; exec "$@"')
    _program(tmp_path / "python" / "bin" / "python", f'[ "$2" = pip ] && exit 0; exec "{sys.executable}" "$@"')
    (tmp_path / "ready").touch()
    env = {
        **os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "SHOP_REPO": str(repo),
        "SHOP_PYTHON": str(tmp_path / "python"), "SHOP_READY": str(tmp_path / "ready"),
    }
    return origin, tmp_path, env


def _shop(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], env=env, capture_output=True, text=True, check=False)


def test_deploys_the_newest_main_and_rolls_back(server: tuple[Path, Path, dict[str, str]]) -> None:
    origin, _, env = server
    _git(origin, "commit", "-qm", "second", "--allow-empty")
    newest = _git(origin, "rev-parse", "HEAD")
    assert _shop(env, "deploy", "main").stdout == f"deploy {newest} 0.0.0.0\n"
    assert _shop(env, "rollback", "main").stdout == "rollback 0.0.0.0\n"
    assert _shop(env, "rollback", "a" * 40).stdout == f"rollback {'a' * 40} 0.0.0.0\n"


def test_an_old_commit_is_deployed_with_the_newest_tool(server: tuple[Path, Path, dict[str, str]]) -> None:
    origin, _, env = server
    oldest = _git(origin, "rev-parse", "HEAD")
    tool = origin / "examples" / "microservices-lab" / "scripts" / "deploy.py"
    tool.write_text("import sys; print('newest tool', *sys.argv[1:])", encoding="utf-8")
    _git(origin, "commit", "-qam", "improve the tool")
    assert _shop(env, "deploy", oldest).stdout == f"newest tool deploy {oldest}\n"


def test_refuses_a_commit_that_is_not_on_main(server: tuple[Path, Path, dict[str, str]]) -> None:
    origin, _, env = server
    _git(origin, "checkout", "-qb", "unreviewed")
    _git(origin, "commit", "-qm", "unreviewed", "--allow-empty")
    result = _shop(env, "deploy", _git(origin, "rev-parse", "HEAD"))
    assert result.returncode == 1 and not result.stdout


def test_waits_for_the_first_boot(server: tuple[Path, Path, dict[str, str]]) -> None:
    _, folder, env = server
    (folder / "ready").unlink()
    result = _shop(env, "history")
    assert result.returncode == 1 and "still being set up" in result.stderr
