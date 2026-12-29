"""The fix pull request: approved, exactly one, never merged. GitHub is a small local stand-in; nothing real is called."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend.api import JobRepository, create_app, fix_requests_table
from cloudrca_backend.fix_pull_request import GitHub, load_github
from fastapi.testclient import TestClient
from sqlalchemy import update

COMMIT = "b" * 40
MERGED = {"number": 82, "node_id": "PR_82", "merged_at": "2026-12-28T18:00:00Z", "merge_commit_sha": COMMIT, "head": {"ref": "demo/pool-size"}}
CAUSE = "The orders database connection pool is exhausted. closes #1 @everyone ``` password=hunter2secret"


class FakeGitHub:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, Any]] = []
        self.commit_pulls: list[dict[str, Any]] = [MERGED]
        self.existing: list[dict[str, Any]] = []
        self.answer: dict[str, Any] = {"data": {"revertPullRequest": {"revertPullRequest": {"number": 90, "url": "https://github.com/team/shop/pull/90"}}}}
        self.status = 200

    @property
    def created(self) -> list[Any]:
        return [body["variables"] for method, _, body in self.calls if method == "POST"]


@pytest.fixture
def fake() -> Iterator[tuple[FakeGitHub, GitHub]]:
    fake = FakeGitHub()

    class Handler(BaseHTTPRequestHandler):
        def reply(self, method: str) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or "null")
            fake.calls.append((method, self.path, body))
            assert self.headers["Authorization"] == "Bearer test-token"
            answer = fake.answer if method == "POST" else fake.commit_pulls if "/commits/" in self.path else fake.existing
            self.send_response(fake.status)
            self.end_headers()
            self.wfile.write(json.dumps(answer).encode())

        def do_GET(self) -> None:
            self.reply("GET")

        def do_POST(self) -> None:
            self.reply("POST")

        def log_message(self, format: str, *args: object) -> None: ...

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield fake, GitHub("team/shop", "test-token", f"http://127.0.0.1:{server.server_port}")
    server.shutdown()
    server.server_close()


def start(tmp_path: Path, github: GitHub | None, *, rollback: str | None = "recovered", key: str = "incident-one") -> tuple[TestClient, str, JobRepository]:
    client = TestClient(create_app(tmp_path / "jobs.sqlite3", github=github))
    repository = JobRepository(tmp_path / "jobs.sqlite3")
    job = client.post("/api/v1/analysis-jobs", json={"payload": {}}).json()["job_id"]

    def save(kind: str, payload: dict[str, Any]) -> str:
        return str(client.post(f"/api/v1/analysis-jobs/{job}/artifacts?kind={kind}", json=payload).json()["artifact_id"])

    save("event", {"event_id": "e1", "timestamp": "2026-12-28T18:01:00Z", "service": "orders", "message": "DatabasePoolExhausted"})
    save("event", {"event_id": "e2", "timestamp": "2026-12-28T18:01:00Z", "service": "orders", "message": "not cited"})
    save("report", {"incident_id": key, "probable_root_cause": CAUSE, "confidence": {"score": 0.9}, "evidence": [{"reference_id": "e1"}]})
    incident = save("incident", {"incident_id": key, "event_ids": ["e1", "e2"]})
    if rollback:
        assert repository.claim_rollback(key, "Asha")
        change = {"version": "v2", "commit": COMMIT, "author": "Dev", "summary": "Smaller pool", "deployed_at": "2026-12-28T18:00:00Z"}
        repository.finish_rollback(key, rollback, {
            "change": change, "restored": {"restored_version": "v1"}, "orders_before": [503] * 3, "orders_after": [201] * 3,
        })
    return client, f"/api/v1/incidents/{incident}/fix-pull-request", repository


def approve(client: TestClient, path: str) -> Any:
    return client.post(path, json={"approver_name": "Asha"})


def test_two_clicks_open_one_pull_request_and_nothing_is_merged(tmp_path: Path, fake: tuple[FakeGitHub, GitHub]) -> None:
    server, github = fake
    client, path, _ = start(tmp_path, github)
    assert client.get(path).json()["state"] == "ready" and server.calls == [], "looking must never open anything"
    with ThreadPoolExecutor(4) as pool:
        answers = sorted(answer.status_code for answer in pool.map(lambda _: approve(client, path), range(4)))
    assert answers == [201, 409, 409, 409]
    [created] = server.created
    assert created["id"] == "PR_82"
    done = client.get(path).json()
    assert (done["state"], done["approved_by"], done["detail"]["url"]) == ("opened", "Asha", "https://github.com/team/shop/pull/90")
    assert not any("merge" in f"{target} {json.dumps(body)}".lower().replace("never merges", "").replace("and merge it", "") for _, target, body in server.calls)
    # A second incident caused by the same bad commit shares its pull request.
    _, other, _ = start(tmp_path, github, key="incident-two")
    assert approve(client, other).status_code == 409 and client.get(other).json()["detail"]["number"] == 90
    assert len(server.created) == 1


def test_the_pull_request_explains_itself_and_cannot_be_abused_by_log_text(tmp_path: Path, fake: tuple[FakeGitHub, GitHub]) -> None:
    server, github = fake
    client, path, _ = start(tmp_path, github)
    approve(client, path)
    body = server.created[0]["body"]
    assert COMMIT in body and "DatabasePoolExhausted" in body and "[503, 503, 503]" in body and "not cited" not in body
    assert "hunter2secret" not in body
    outside_code = "".join(body.split("```")[::2])
    assert "@everyone" not in outside_code and "closes #1" not in outside_code and "Asha" not in outside_code


@pytest.mark.parametrize("rollback", [None, "running", "blocked", "not_recovered"])
def test_a_fix_that_is_not_approved_and_proven_is_refused(tmp_path: Path, fake: tuple[FakeGitHub, GitHub], rollback: str | None) -> None:
    server, github = fake
    client, path, _ = start(tmp_path, github, rollback=rollback)
    assert client.get(path).json()["state"] == "waiting"
    assert approve(client, path).status_code == 409 and server.calls == []


def test_an_approval_needs_a_name_and_a_configured_repository(tmp_path: Path, fake: tuple[FakeGitHub, GitHub]) -> None:
    client, path, _ = start(tmp_path, None)
    assert client.get(path).json()["state"] == "off" and approve(client, path).status_code == 409
    (tmp_path / "other").mkdir()
    client, path, _ = start(tmp_path / "other", fake[1])
    assert client.post(path, json={"approver_name": "  "}).status_code == 422 and fake[0].calls == []


def test_a_failure_is_shown_and_can_be_tried_again(tmp_path: Path, fake: tuple[FakeGitHub, GitHub]) -> None:
    server, github = fake
    client, path, _ = start(tmp_path, github)
    server.status = 403
    assert approve(client, path).json()["state"] == "failed"
    assert "403" in client.get(path).json()["detail"]["message"]
    server.status, answer = 200, server.answer
    server.answer = {"data": {"revertPullRequest": None}, "errors": [{"message": "Merge conflict"}]}
    assert "Merge conflict" in approve(client, path).json()["detail"]["message"]
    server.answer = answer
    assert approve(client, path).json()["state"] == "opened"


def test_a_pull_request_github_already_has_is_reused(tmp_path: Path, fake: tuple[FakeGitHub, GitHub]) -> None:
    server, github = fake
    server.existing = [{"number": 83, "html_url": "https://github.com/team/shop/pull/83"}]
    client, path, _ = start(tmp_path, github)
    assert approve(client, path).json()["detail"]["number"] == 83 and server.created == []
    assert any("head=team%3Arevert-82-demo/pool-size" in target for _, target, _ in server.calls)


def test_a_commit_without_its_own_pull_request_is_left_to_an_engineer(tmp_path: Path, fake: tuple[FakeGitHub, GitHub]) -> None:
    server, github = fake
    server.commit_pulls = [{**MERGED, "merge_commit_sha": "c" * 40}, {**MERGED, "merged_at": None}]
    client, path, _ = start(tmp_path, github)
    answer = approve(client, path).json()
    assert answer["state"] == "failed" and "by hand" in answer["detail"]["message"] and server.created == []


def test_an_interrupted_attempt_can_be_tried_again(tmp_path: Path, fake: tuple[FakeGitHub, GitHub]) -> None:
    client, path, repository = start(tmp_path, fake[1])
    assert repository.claim_fix(COMMIT, "Asha")
    assert client.get(path).json()["state"] == "running" and approve(client, path).status_code == 409
    old = (datetime.now(UTC) - timedelta(minutes=5)).isoformat()
    with repository.engine.begin() as connection:
        connection.execute(update(fix_requests_table).values(approved_at=old))
    assert client.get(path).json()["state"] == "failed" and approve(client, path).json()["state"] == "opened"


def test_settings_turn_it_on_only_when_complete_and_never_show_the_token() -> None:
    assert load_github({}) is None
    github = load_github({"CLOUDRCA_FIX_REPOSITORY": "team/shop", "CLOUDRCA_FIX_GITHUB_TOKEN": "test-token"})
    assert github and "test-token" not in repr(github)
    for wrong in ({"CLOUDRCA_FIX_REPOSITORY": "team/shop"}, {"CLOUDRCA_FIX_GITHUB_TOKEN": "x"}, {"CLOUDRCA_FIX_REPOSITORY": "https://github.com/team/shop", "CLOUDRCA_FIX_GITHUB_TOKEN": "x"}):
        with pytest.raises(ValueError):
            load_github(wrong)
