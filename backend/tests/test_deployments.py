import subprocess
import time
from datetime import UTC, datetime, timedelta

from cloudrca_backend.api import JobRepository, create_app, deployments_table
from cloudrca_backend.contracts import NormalizedEvent
from cloudrca_backend.deployment_correlation import Deployment, correlate
from cloudrca_backend.reporting import render_deployments
from cloudrca_backend.source_diff import add_source
from fastapi.testclient import TestClient
from sqlalchemy import func, select

NOW = datetime(2026, 10, 30, 10, 4, tzinfo=UTC)
BAD = dict(
    service="microservices-lab",
    services_changed=["orders", "gateway"],
    healthy=False,
    version="v2",
    author="Tester",
    commit="abcdef0",
    previous_commit="1234567",
    deployed_at="2026-10-30T10:00:00Z",
    files_changed=["orders/app.py"],
    action="deploy",
    summary="test",
)


def event(service="orders", level="error", seconds=0, message="orders/app.py:2"):
    return NormalizedEvent.model_validate(
        dict(
            event_id=f"{service}-{seconds}",
            source="test",
            timestamp=NOW + timedelta(seconds=seconds),
            layer="application" if service else "database",
            service=service,
            severity=level,
            message=message,
            metadata={"source_attributes": {"reporting_service": "orders"}} if not service else {},
            provenance={"kind": "observed", "source": "test"},
        )
    )


def test_six_field_deployment_and_explicit_empty_services(tmp_path):
    from secrets import token_urlsafe

    db = tmp_path / "six.db"
    key = token_urlsafe()
    client = TestClient(create_app(db, ingest_keys={"demo": key}), headers={"X-API-Key": key})
    record = {k: BAD[k] for k in ("version", "commit", "author", "deployed_at", "files_changed")}
    record["service"] = "orders"
    url = "/api/v1/deployments"
    assert client.post(url, json=record).status_code == 200
    empty = record | {"services_changed": [], "commit": "bbbbbbb", "deployed_at": "2026-10-30T10:03:00Z"}
    assert client.post(url, json=empty).status_code == 200
    lookup = JobRepository(db).latest_deployment
    assert correlate([event()], lookup).matches[0].deployment.commit == record["commit"]
    assert correlate([event("inventory")], lookup).status == "No recent change found"


def test_ingest_and_match(tmp_path):
    db = tmp_path / "jobs.db"
    from secrets import token_urlsafe

    key = token_urlsafe()
    client = TestClient(create_app(db, ingest_keys={"demo": key}))
    client.headers["X-API-Key"] = key
    url = "/api/v1/deployments"
    assert client.post(url, headers={"x-api-key": token_urlsafe()}, json=BAD).status_code == 401
    assert TestClient(create_app(db)).post(url, json=BAD).status_code == 401
    for invalid in [
        {"action": "delete"},
        {"diff": "x" * 65537},
        {"services_changed": "orders"},
        {"deployed_at": "2026-01-01T00:00:00"},
        {"deployed_at": "2026-01-01T00:00:00+02:00"},
        {"commit": "--help"},
        {"files_changed": ["../app.py"]},
        {"files_changed": ["C:\\private.py"]},
    ]:
        assert client.post(url, json=BAD | invalid).status_code == 422
    patch = "diff --git a/orders/app.py b/orders/app.py\n@@ -1 +1 @@\n-old\n+password = 'hidden'"
    accepted = client.post(url, json=BAD | {"diff": patch})
    assert accepted.status_code == 200 and "hidden" not in accepted.text
    for _ in range(2):
        assert client.post(url, json=BAD).json()["healthy"] is False
    repo = JobRepository(db)
    with repo.engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(deployments_table)) == 3
    lookup = repo.latest_deployment
    assert not correlate([event("microservices-lab")], lookup).matches
    errors = [
        event("gateway"),
        event("other"),
        event(seconds=20),
        event(None, "critical"),
        event(level="info", seconds=-300),
    ]
    for delay in [0, 1, -86401]:
        repo.save_deployment(
            Deployment.model_validate(BAD | {"deployed_at": NOW + timedelta(seconds=delay), "version": "excluded"})
        )
    matches = correlate(errors, lookup).matches
    assert [m.service for m in matches] == ["gateway", "orders"]
    assert matches[1].deployment.summary == "test" and matches[1].deployment.action == "deploy"
    assert "[redacted]" in matches[1].deployment.diff
    assert matches[1].elapsed_seconds == 240 and matches[1].deployment.commit == "abcdef0"
    assert [e.event_id for e in matches[1].errors] == ["None-0", "orders-20"]
    repo.save_deployment(Deployment.model_validate(BAD | {"deployed_at": NOW - timedelta(seconds=5)}))
    assert correlate(errors, lookup).matches[0].elapsed_seconds == 5
    assert correlate([event("other")], lookup).status == "No recent change found"


def test_order_independent_and_window(tmp_path):
    results = []
    for i, commits in enumerate([("aaaaaaa", "bbbbbbb"), ("bbbbbbb", "aaaaaaa")]):
        repo = JobRepository(tmp_path / f"{i}.db")
        for commit in commits:
            repo.save_deployment(Deployment.model_validate(BAD | {"commit": commit}))
        results.append(correlate([event()], repo.latest_deployment))
        assert not correlate([event(seconds=3600)], repo.latest_deployment, 1).matches
        assert not correlate([event(seconds=86400)], repo.latest_deployment).matches
    assert results[0] == results[1] and results[0].matches
    unmatched = correlate([event(seconds=-240)], repo.latest_deployment)
    assert "No recent change found" in render_deployments(unmatched)
    assert not correlate([event(seconds=-241)], repo.latest_deployment).matches
    assert correlate([event(seconds=86400 - 240)], repo.latest_deployment).matches


def test_git_patch_and_report(tmp_path):
    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", "-c", "commit.gpgsign=false", *args],
            cwd=tmp_path,
            text=True,
        ).strip()

    git("init", "-q")
    folder = tmp_path / "examples/microservices-lab/orders"
    folder.mkdir(parents=True)
    path = folder / "app.py"
    path.write_text("a\nold\nc\n")
    git("add", ".")
    git("commit", "-qm", "fixture base")
    base = git("rev-parse", "HEAD")
    path.write_text("a\nnew\nc\npassword = 'hidden'\n")
    (folder / "secrets.py").write_text("private material")
    (folder / "directory.py").mkdir()
    (folder / "directory.py/secrets.py").write_text("private material")
    (folder / "binary.py").write_bytes(b"\x00\x01")
    git("add", ".")
    git("commit", "-qm", "fixture change")
    head = git("rev-parse", "HEAD")

    from cloudrca_backend.roottrace_diff import capture

    patch = capture(folder.parent, base, head, ["orders/app.py"])
    assert "+new" in patch and "hidden" not in patch
    recorded = Deployment.model_validate(BAD | {"diff": patch, "commit": head, "previous_commit": base})
    evidence_from_record = correlate([event()], lambda *_: recorded).matches[0]
    add_source(evidence_from_record, None, time.monotonic() + 2)
    assert evidence_from_record.lines[1].text == "new"
    assert evidence_from_record.lines[1].references == ["orders-0"]

    def evidence(**updates):
        record = Deployment.model_validate(BAD | dict(previous_commit=base, commit=head) | updates)
        result = correlate([event(), event(seconds=1, message="other/app.py:2")], lambda *_: record)
        add_source(result.matches[0], tmp_path, time.monotonic() + 10)
        return result

    result = evidence(files_changed=["orders/app.py", "orders/secrets.py", "orders/binary.py"])
    match = result.matches[0]
    assert "Previous deployment" in match.comparison
    assert [(line.old_line, line.new_line, line.text) for line in match.lines] == [
        (2, None, "old"),
        (None, 2, "new"),
        (None, 4, "[redacted]"),
    ]
    assert match.lines[1].references == ["orders-0"]
    report = render_deployments(result)
    assert head in report and "orders/app.py:+2" in report and "orders-0" in report
    assert "hidden" not in report and "private material" not in report
    assert "First parent" in evidence(previous_commit=None).matches[0].comparison
    for overrides in [
        dict(commit="f" * 40),
        dict(files_changed=[]),
        dict(commit=base, previous_commit=None),
        dict(files_changed=["orders/binary.py"]),
        dict(files_changed=["orders/directory.py"]),
    ]:
        assert evidence(**overrides).matches[0].comparison == "Source diff unavailable"
    path.write_text("new line\n" * 100)
    git("commit", "-qam", "many lines")
    truncated = evidence(commit=git("rev-parse", "HEAD")).matches[0]
    assert len(truncated.lines) == 80 and "partial" in truncated.comparison
    path.write_text("x" * 70000)
    git("commit", "-qam", "oversize")
    oversized = evidence(commit=git("rev-parse", "HEAD")).matches[0]
    assert not oversized.lines and oversized.comparison == "Source diff unavailable"
