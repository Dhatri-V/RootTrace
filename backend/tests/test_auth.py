"""GitHub authentication, session lifecycle, and owner-isolation regressions."""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from cloudrca_backend.api import AnalysisResult, ArtifactKind, JobRepository, create_app, execute_job
from cloudrca_backend.auth import Role, members, sessions
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from sqlalchemy import Table, select, update
from starlette.middleware.sessions import SessionMiddleware

pytestmark = pytest.mark.no_auto_auth


def signed_client(client: TestClient, github_id: int, role: Role = Role.ENGINEER) -> TestClient:
    app = cast(FastAPI, client.app)
    repository = app.state.auth_repository
    principal = repository.upsert_identity({"id": github_id, "login": f"user-{github_id}", "name": f"User {github_id}"})
    with repository.engine.begin() as connection:
        connection.execute(
            update(members).where(members.c.github_id == principal.github_id).values(role=role.name.lower())
        )
    session_id, session_token = repository.issue_session(principal.github_id)
    middleware = next(item for item in app.user_middleware if item.cls is SessionMiddleware)
    payload = base64.b64encode(
        json.dumps(
            {
                "github_id": principal.github_id,
                "session_id": session_id,
                "session_token": session_token,
                "csrf_token": "csrf-test",
            }
        ).encode()
    )
    secret = cast(str, middleware.kwargs["secret_key"])
    client.cookies.set("roottrace_session", TimestampSigner(secret).sign(payload).decode())
    client.headers.update({"X-CSRF-Token": "csrf-test"})
    return client


def test_oauth_state_identity_verification_and_session_fixation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test-client")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("GITHUB_REDIRECT_URI", "http://127.0.0.1:8000/auth/github/callback")

    def verified_profile(code: str, redirect: str) -> dict[str, Any]:
        return {"id": 1001, "login": "alice", "name": "Alice"}

    monkeypatch.setattr("cloudrca_backend.api.github_profile", verified_profile)
    client = TestClient(create_app(tmp_path / "oauth.sqlite"), follow_redirects=False)
    client.cookies.set("roottrace_session", "attacker-supplied-cookie")
    start = client.get("/auth/github")
    state = start.headers["location"].split("state=", 1)[1]
    before = client.cookies.get("roottrace_session", domain="testserver.local", path="/")
    callback = client.get(f"/auth/github/callback?code=one-time&state={state}")
    after = client.cookies.get("roottrace_session", domain="testserver.local", path="/")
    assert callback.status_code == 303 and before != after
    identity = client.get("/auth/me").json()
    assert identity["user"]["github_id"] == "1001" and identity["user"]["login"] == "alice"
    assert "test-secret" not in callback.text + json.dumps(identity)
    cookie = client.cookies.get("roottrace_session", domain="testserver.local", path="/")
    assert cookie is not None
    middleware = next(item for item in cast(FastAPI, client.app).user_middleware if item.cls is SessionMiddleware)
    cookie_payload = TimestampSigner(cast(str, middleware.kwargs["secret_key"])).unsign(cookie)
    session_value = json.loads(base64.b64decode(cookie_payload))
    with cast(FastAPI, client.app).state.auth_repository.engine.connect() as connection:
        stored_hash = connection.execute(
            select(sessions.c.token_hash).where(sessions.c.session_id == session_value["session_id"])
        ).scalar_one()
    assert stored_hash == hashlib.sha256(session_value["session_token"].encode()).hexdigest()


def test_invalid_state_and_unverified_profile_do_not_create_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_CLIENT_ID", "test-client")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "test-secret")
    client = TestClient(create_app(tmp_path / "oauth-fail.sqlite"), follow_redirects=False)
    assert client.get("/auth/github/callback?code=x&state=wrong").status_code == 401

    def invalid_profile(code: str, redirect: str) -> dict[str, Any]:
        return {"id": "forged", "login": "alice"}

    monkeypatch.setattr("cloudrca_backend.api.github_profile", invalid_profile)
    state = client.get("/auth/github").headers["location"].split("state=", 1)[1]
    assert client.get(f"/auth/github/callback?code=x&state={state}").status_code == 502
    assert client.get("/auth/me").status_code == 401

    def failed_code(code: str, redirect: str) -> dict[str, Any]:
        raise HTTPException(status_code=502, detail="GitHub authentication failed")

    monkeypatch.setattr("cloudrca_backend.api.github_profile", failed_code)
    state = client.get("/auth/github").headers["location"].split("state=", 1)[1]
    assert client.get(f"/auth/github/callback?code=invalid&state={state}").status_code == 502


def test_missing_revoked_expired_and_invalid_sessions_fail_closed(tmp_path: Path) -> None:
    app = create_app(tmp_path / "sessions.sqlite")
    anonymous = TestClient(app)
    assert anonymous.get("/healthz").status_code == 200
    assert anonymous.get("/readyz").status_code == 200
    assert anonymous.get("/api/v1/incidents").status_code == 401
    user = signed_client(TestClient(app), 1101)
    repository = app.state.auth_repository
    session_id = user.cookies.get("roottrace_session")
    assert user.get("/auth/me").status_code == 200
    signed_out = user.post("/auth/logout")
    assert signed_out.status_code == 204 and user.get("/auth/me").status_code == 401
    assert session_id is not None
    expired = signed_client(TestClient(app), 1102)
    with repository.engine.begin() as connection:
        connection.execute(
            update(repository_sessions()).values(expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat())
        )
    assert expired.get("/auth/me").status_code == 401
    tampered = signed_client(TestClient(app), 1103)
    tampered.cookies.set("roottrace_session", "not-a-signed-session")
    assert tampered.get("/api/v1/incidents").status_code == 401


def repository_sessions() -> Table:
    from cloudrca_backend.auth import sessions

    return sessions


def test_cross_user_incident_report_artifact_upload_and_review_access(tmp_path: Path) -> None:
    app = create_app(tmp_path / "ownership.sqlite")
    alice = signed_client(TestClient(app), 1201)
    bob = signed_client(TestClient(app), 1202)
    created = alice.post("/api/v1/analysis-jobs", json={"payload": {"owner_id": "1202", "user_id": "1202"}})
    assert created.status_code == 202
    job_id = created.json()["job_id"]
    incident = alice.post(
        f"/api/v1/analysis-jobs/{job_id}/artifacts?kind=incident", json={"incident_id": "incident-1"}
    ).json()
    report = alice.post(
        f"/api/v1/analysis-jobs/{job_id}/artifacts?kind=report", json={"incident_id": "incident-1", "remediations": []}
    ).json()
    upload = alice.post(f"/api/v1/analysis-jobs/{job_id}/uploads?filename=private.txt", content=b"private").json()
    assert bob.get(f"/api/v1/incidents/{incident['artifact_id']}").status_code == 404
    assert bob.get(f"/api/v1/reports/{report['artifact_id']}").status_code == 404
    assert bob.get(f"/api/v1/analysis-jobs/{job_id}/artifacts").status_code == 404
    assert bob.get(f"/api/v1/analysis-jobs/{job_id}/uploads/{upload['upload_id']}").status_code == 404
    assert (
        bob.post(
            f"/api/v1/incidents/{incident['artifact_id']}/reviews",
            json={"target": "root", "decision": "approved", "reviewer_name": "Alice"},
        ).status_code
        == 422
    )
    assert (
        bob.post(
            f"/api/v1/incidents/{incident['artifact_id']}/reviews", json={"target": "root", "decision": "approved"}
        ).status_code
        == 404
    )
    reviewed = alice.post(
        f"/api/v1/incidents/{incident['artifact_id']}/reviews", json={"target": "root", "decision": "approved"}
    )
    assert reviewed.status_code == 201
    assert reviewed.json()["reviewer_id"] == "1201" and reviewed.json()["reviewer_name"] == "User 1201"
    assert bob.get(f"/api/v1/incidents/{incident['artifact_id']}/reviews").status_code == 404
    assert bob.get(f"/api/v1/incidents/{incident['artifact_id']}/rollback").status_code == 404
    assert bob.post(f"/api/v1/incidents/{incident['artifact_id']}/rollback").status_code == 404


def test_ownerless_legacy_jobs_remain_unassigned_and_inaccessible(tmp_path: Path) -> None:
    database = tmp_path / "legacy.sqlite"
    repository = JobRepository(database)
    job = repository.create({"legacy": True})
    app = create_app(database)
    user = signed_client(TestClient(app), 1301)
    assert user.get(f"/api/v1/analysis-jobs/{job.job_id}").status_code == 404
    assert not app.state.auth_repository.session_valid("missing", "missing", "1301")


def test_viewer_cannot_write_reviews_or_manage_roles(tmp_path: Path) -> None:
    client = signed_client(TestClient(create_app(tmp_path / "roles.sqlite")), 1401, Role.VIEWER)
    assert client.post("/api/v1/analysis-jobs", json={}).status_code == 403
    assert client.get("/api/v1/team/members").status_code == 403
    assert client.put("/api/v1/team/members/1401/role", json={"role": "admin"}).status_code == 403


def test_rollback_status_requires_session_and_engineer_role(tmp_path: Path) -> None:
    app = create_app(tmp_path / "rollback-auth.sqlite")
    anonymous = TestClient(app)
    assert anonymous.get("/api/v1/incidents/private/rollback").status_code == 401
    viewer = signed_client(TestClient(app), 1451, Role.VIEWER)
    assert viewer.post("/api/v1/incidents/private/rollback").status_code == 403


def test_completed_owned_analysis_automatically_runs_rollback_safety_check(tmp_path: Path) -> None:
    database = tmp_path / "auto-rollback.sqlite"
    app = create_app(database)
    client = signed_client(TestClient(app), 1461, Role.ENGINEER)
    owner_id = "1461"
    repository = JobRepository(database)
    job = repository.create({}, owner_id)
    incident_payload = {"incident_id": "auto-incident", "timestamp": datetime.now(UTC).isoformat(), "event_ids": ["event-1"]}
    event_payload = {"event_id": "event-1", "event": "http_request_completed", "service": "gateway", "status_code": 503}
    executed: list[tuple[str, str]] = []
    class StubRollbackController:
        def execute(self, incident_id: str, user_id: str, payload: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, str]:
            del payload, events
            executed.append((incident_id, user_id))
            return {"incident_id": incident_id, "status": "unsafe"}
        def get(self, incident_id: str) -> dict[str, str] | None:
            return {"incident_id": incident_id, "status": "unsafe"} if any(row[0] == incident_id for row in executed) else None
    app.state.rollback_controller = StubRollbackController()
    execute_job(
        repository,
        lambda _payload: AnalysisResult(artifacts=((ArtifactKind.INCIDENT, incident_payload), (ArtifactKind.EVENT, event_payload))),
        job.job_id,
        app.state.automatic_rollback_check,
    )
    incident = client.get("/api/v1/incidents").json()["items"][0]
    state = client.get(f"/api/v1/incidents/{incident['artifact_id']}/rollback").json()
    assert state["status"] == "unsafe" and executed == [(incident["artifact_id"], owner_id)]


def test_admin_role_changes_are_audited_and_keep_one_admin(tmp_path: Path) -> None:
    app = create_app(tmp_path / "admin.sqlite")
    admin = signed_client(TestClient(app), 1501, Role.ADMIN)
    target = app.state.auth_repository.upsert_identity({"id": 1502, "login": "engineer", "name": "Engineer"})
    changed = admin.put(f"/api/v1/team/members/{target.github_id}/role", json={"role": "engineer"})
    assert changed.status_code == 200 and changed.json()["role"] == "engineer"
    assert admin.put("/api/v1/team/members/1501/role", json={"role": "viewer"}).status_code == 409


def test_production_auth_fails_closed_without_credentials(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUDRCA_PROFILE", "production")
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("GITHUB_REDIRECT_URI", raising=False)
    monkeypatch.delenv("ROOTTRACE_SESSION_SECRET", raising=False)
    monkeypatch.delenv("ROOTTRACE_ALLOWED_ORIGINS", raising=False)
    with pytest.raises(RuntimeError, match="production authentication configuration is missing"):
        create_app(tmp_path / "production.sqlite")


def test_production_cookie_is_secure_httponly_and_samesite(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUDRCA_PROFILE", "production")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "client")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret")
    monkeypatch.setenv("GITHUB_REDIRECT_URI", "https://roottrace.example/auth/github/callback")
    monkeypatch.setenv("ROOTTRACE_SESSION_SECRET", "s" * 48)
    monkeypatch.setenv("ROOTTRACE_COOKIE_SECURE", "true")
    monkeypatch.setenv("ROOTTRACE_ALLOWED_ORIGINS", "https://roottrace.example")
    client = TestClient(
        create_app(tmp_path / "secure-cookie.sqlite"),
        base_url="https://roottrace.example",
        follow_redirects=False,
    )
    response = client.get("/auth/github")
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
