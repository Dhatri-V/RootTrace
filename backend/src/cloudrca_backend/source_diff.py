"""Optional, local-only Git evidence. Never read source from the working tree."""

import re
import subprocess
from pathlib import Path

from .deployment_correlation import ChangeLine, Match
from .roottrace_diff import HUNK, MAX_FILES, MAX_LINES, MAX_PATCH, PRIVATE, SOURCE, git_bytes, safe_text

LAB = "examples/microservices-lab/"


def _lines(path: str, patch: str, match: Match) -> list[ChangeLine]:
    old = new = 0
    result: list[ChangeLine] = []
    for line in patch.split("\n"):
        if len(result) > MAX_LINES:
            break
        header = HUNK.match(line)
        if header:
            old, new = map(int, header.groups())
        elif not (old or new):
            continue
        elif line.startswith(" "):
            old += 1
            new += 1
        elif line.startswith("-"):
            result.append(ChangeLine(path=path, old_line=old, text=safe_text(line[1:])))
            old += 1
        elif line.startswith("+"):
            # Only deployed lines can be referenced by a runtime traceback.
            marker = re.compile(r'(?:^|[\s("/])' + re.escape(path) + rf'(?::|", line ){new}(?!\d)')
            refs = [e.event_id for e in match.errors if marker.search(e.message.replace("\\", "/"))]
            result.append(ChangeLine(path=path, new_line=new, text=safe_text(line[1:]), references=refs))
            new += 1
    return result


def add_source(match: Match, root: Path | None, deadline: float) -> None:
    record = match.deployment
    if record.diff:
        # The lab captures ordinary unified patches with lab-relative paths.
        pieces = re.split(r"(?m)^diff --git ", record.diff)
        if len(pieces) == 1 and len(record.files_changed) == 1:
            single = record.files_changed[0]
            pieces.append(f"a/{single} b/{single}\n{record.diff}")
        for section in pieces[1 : MAX_FILES + 1]:
            header, _, body = section.partition("\n")
            path = next((f for f in record.files_changed if header == f"a/{f} b/{f}"), None)
            if path and not PRIVATE.search(path) and Path(path).suffix.lower() in SOURCE:
                match.lines.extend(_lines(path, body, match))
        if match.lines:
            base_label = record.previous_commit or "unspecified base"
            match.comparison = f"Recorded diff: {base_label} -> {record.commit}"
            if len(match.lines) > MAX_LINES or len(pieces) > MAX_FILES + 1:
                match.comparison += " (partial)"
                del match.lines[MAX_LINES:]
            return
    if not root or not record.files_changed:
        return
    try:
        if not (root / ".git").exists():
            return

        def resolve(rev: str) -> str:
            if not re.fullmatch(r"[a-fA-F0-9]{7,40}|[a-fA-F0-9]{64}", rev):
                raise ValueError
            oid = git_bytes(root, deadline, 128, "rev-parse", "--verify", rev + "^{commit}").decode().strip()
            if not oid.startswith(rev.lower()):
                raise ValueError("Expected an object ID, not a named reference")
            return oid

        head = resolve(record.commit)
        if record.previous_commit:
            base = resolve(record.previous_commit)
            label = "Previous deployment"
        else:
            base = git_bytes(root, deadline, 128, "rev-parse", "--verify", head + "^1").decode().strip()
            label = "First parent"
        prefix = LAB if record.service == "microservices-lab" else ""
        paths = list(dict.fromkeys(record.files_changed))
        partial = len(paths) > MAX_FILES
        remaining = MAX_PATCH
        for path in paths[:MAX_FILES]:
            if (
                Path(path).suffix.lower() not in SOURCE
                or PRIVATE.search(path)
                or any(part.startswith(".") for part in path.split("/"))
            ):
                partial = True
                continue
            target = prefix + path if not path.startswith(LAB) else path
            patch = git_bytes(
                root,
                deadline,
                remaining,
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "--raw",
                "-z",
                "--patch",
                "--no-color",
                "-U0",
                base,
                head,
                "--",
                target,
            )
            remaining -= len(patch)
            # A literal pathspec can still select a directory. Require exactly one regular file.
            raw, _, body = patch.partition(b"\0\0")
            modes, _, name = raw.partition(b"\0")
            if name != target.encode() or not re.match(rb"^:(100644|100755|000000) (100644|100755|000000) ", modes):
                partial = True
                continue
            if b"\x00" in body or b"PRIVATE KEY-----" in body:
                partial = True
                continue
            changes = _lines(path, body.decode(), match)
            if not changes:
                partial = True
            match.lines.extend(changes)
            if len(match.lines) > MAX_LINES:
                del match.lines[MAX_LINES:]
                partial = True
                break
        if match.lines:
            match.comparison = f"{label}: {base} -> {head}" + (" (partial)" if partial else "")
    except (OSError, ValueError, OverflowError, subprocess.SubprocessError):
        match.lines.clear()
