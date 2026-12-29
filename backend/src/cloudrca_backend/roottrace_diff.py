"""Standard-library Git helpers shared with the standalone shop deployment script."""

import os
import re
import subprocess
import threading
import time
from pathlib import Path

if __package__:
    from .redaction import redact_text
else:
    # deploy.py loads the two standard-library modules without backend dependencies.
    from importlib import import_module

    redact_text = import_module("redaction").redact_text

MAX_PATCH = 64 * 1024
MAX_LINES = 80
MAX_FILES = 8
SOURCE = {".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".go", ".rs", ".rb", ".c", ".cpp", ".cs", ".php", ".sql", ".kt"}
PRIVATE = re.compile(
    r"(?i)secret|password|passwd|credential|token|api[_-]?key|private[_-]?key|authorization|bearer |\.env|-----BEGIN|://[^/\s]+@|[A-Za-z0-9_+=]{32,}|AKIA[A-Z0-9]{16}|sk-[A-Za-z0-9_-]{16,}"
)
HUNK = re.compile(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def safe_text(value: str) -> str:
    return "[redacted]" if PRIVATE.search(value) else redact_text(value)


def git_bytes(root: Path, deadline: float, limit: int, *args: str) -> bytes:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_TERMINAL_PROMPT="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")
    with subprocess.Popen(
        ["git", "--no-pager", "--literal-pathspecs", *args],
        cwd=root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as proc:
        assert proc.stdout is not None
        timer = threading.Timer(remaining, proc.kill)
        timer.start()
        try:
            output = proc.stdout.read(limit + 1)
            if len(output) > limit:
                proc.kill()
                raise OverflowError
            if proc.wait():
                raise ValueError("Git comparison failed")
            return output
        finally:
            timer.cancel()


def redact_patch(patch: str) -> str:
    if len(patch.encode()) > MAX_PATCH or "\0" in patch:
        raise ValueError("Invalid or oversized diff")
    if "PRIVATE KEY-----" in patch:
        return ""
    lines = []
    for line in patch.split("\n"):
        if line.startswith("index "):
            continue
        if line.startswith(("diff --git ", "--- ", "+++ ")) and PRIVATE.search(line):
            return ""
        if line.startswith(("+", "-", " ")):
            lines.append(line[0] + safe_text(line[1:]))
        else:
            lines.append(safe_text(line))
    result = "\n".join(lines)
    if len(result.encode()) > MAX_PATCH:
        raise ValueError("Oversized redacted diff")
    return result


def capture(root: Path, previous: str, commit: str, files: list[str]) -> str:
    """Only include regular source paths from the lab's Git change list."""
    paths = [
        f
        for f in files
        if Path(f).suffix.lower() in SOURCE
        and not PRIVATE.search(f)
        and not any(part.startswith(".") for part in f.split("/"))
    ][:MAX_FILES]
    if not all(re.fullmatch(r"[a-fA-F0-9]{7,64}", ref) for ref in (previous, commit)):
        return ""
    if not paths:
        return ""
    try:
        patch = git_bytes(
            root,
            time.monotonic() + 5,
            MAX_PATCH,
            "diff",
            "--relative",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--no-renames",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "-U0",
            previous,
            commit,
            "--",
            *paths,
        )
        return redact_patch(patch.decode())
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        return ""
