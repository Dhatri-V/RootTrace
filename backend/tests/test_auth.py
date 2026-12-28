"""GitHub login, signed session, role, and tenant boundary tests."""

from __future__ import annotations

import base64
import json

import pytest
from cloudrca_backend.api import create_app
from cloudrca_backend.auth import Role
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

pytestmark = pytest.mark.no_auto_auth


def client_with_identity(client: TestClient, github_id: int, role: Role) -> TestClient:
    principal = client.app.state.auth_repository.upsert_identity({"id": github_id, "login": f"user-{github_id}", "name": "User"})
    client.app.state.auth_repository.set_role(principal.github_id, role, principal.github_id)
    middleware = next(item for item in client.app.user_middleware if item.cls.__name__ == "SessionMiddleware")
    csrf = "csrf-test-value"
    session_id = client.app.state.auth_repository.issue_session(principal.github_id)
    payload = base64.b64encode(json.dumps({"github_id": principal.github_id, "session_id": session_id, "csrf_token": csrf}).encode())
    cookie = TimestampSigner(middleware.kwargs["secret_key"]).sign(payload).decode()
    client.cookies.set("roottrace_session", cookie)
    client.headers.update({"X-CSRF-Token": csrf})
    return client


def test_github_oauth_success_persists_viewer_and_logout_invalidates_session(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_CLIENT_ID", "client-id-test")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret-never-return-this")
    monkeypatch.setattr("cloudrca_backend.api.github_profile", lambda code, redirect: {"id": 101, "login": "alice", "name": "Alice"})
    client = TestClient(create_app(tmp_path / "auth.sqlite3"), follow_redirects=False)
    login = client.get("/auth/github")
    assert login.status_code == 302
    assert "state=" in login.headers["location"]
    state = login.headers["location"].split("state=", 1)[1]
    callback = client.get(f"/auth/github/callback?code=one-time-code&state={state}")
    assert callback.status_code == 303
    profile = client.get("/auth/me").json()
    assert profile["user"]["login"] == "alice"
    assert profile["user"]["role"] == "viewer"
    assert "secret-never-return-this" not in callback.text + str(profile)
    replay_cookie = client.cookies.get("roottrace_session")
    assert client.post("/auth/logout", headers={"X-CSRF-Token": profile["csrf_token"]}).status_code == 204
    assert client.get("/auth/me").status_code == 401
    client.cookies.set("roottrace_session", replay_cookie)
    assert client.get("/auth/me").status_code == 401


def test_oauth_rejects_invalid_state_and_unconfigured_sign_in(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("GITHUB_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_CLIENT_SECRET", raising=False)
    client = TestClient(create_app(tmp_path / "auth.sqlite3"), follow_redirects=False)
    assert client.get("/auth/github").status_code == 503
    assert client.get("/auth/github/callback?code=x&state=wrong").status_code == 401
    assert client.get("/auth/me").status_code == 401


def test_invalid_oauth_state_clears_pending_session(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GITHUB_CLIENT_ID", "client-id-test")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret-test")
    client = TestClient(create_app(tmp_path / "auth.sqlite3"), follow_redirects=False)
    client.get("/auth/github")
    assert client.get("/auth/github/callback?code=x&state=not-the-state").status_code == 401
    assert client.get("/auth/me").status_code == 401


def test_oauth_provider_failure_does_not_create_session(tmp_path, monkeypatch) -> None:
    from fastapi import HTTPException

    monkeypatch.setenv("GITHUB_CLIENT_ID", "client-id-test")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret-test")

    def fail_exchange(code: str, redirect: str) -> dict[str, object]:
        raise HTTPException(status_code=502, detail="GitHub authentication failed")

    monkeypatch.setattr("cloudrca_backend.api.github_profile", fail_exchange)
    client = TestClient(create_app(tmp_path / "auth.sqlite3"), follow_redirects=False)
    login = client.get("/auth/github")
    state = login.headers["location"].split("state=", 1)[1]
    assert client.get(f"/auth/github/callback?code=bad&state={state}").status_code == 502
    assert client.get("/auth/me").status_code == 401


def test_session_expiration_and_unauthenticated_api(tmp_path) -> None:
    app = create_app(tmp_path / "auth.sqlite3")
    next(item for item in app.user_middleware if item.cls.__name__ == "SessionMiddleware").kwargs["max_age"] = -1
    client = client_with_identity(TestClient(app), 202, Role.ADMIN)
    assert client.get("/auth/me").status_code == 401
    assert TestClient(app).get("/api/v1/incidents").status_code == 401


def test_viewer_engineer_and_admin_permissions(tmp_path) -> None:
    app = create_app(tmp_path / "auth.sqlite3")
    viewer = client_with_identity(TestClient(app), 301, Role.VIEWER)
    engineer = client_with_identity(TestClient(app), 302, Role.ENGINEER)
    admin = client_with_identity(TestClient(app), 303, Role.ADMIN)
    assert viewer.get("/api/v1/incidents").status_code == 200
    assert viewer.post("/api/v1/analysis-jobs", json={}).status_code == 403
    assert engineer.post("/api/v1/analysis-jobs", json={}).status_code == 202
    assert engineer.get("/api/v1/team/members").status_code == 403
    assert admin.get("/api/v1/team/members").status_code == 200
    assert admin.put("/api/v1/team/members/301/role", json={"role": "engineer"}).status_code == 200
    assert viewer.get("/auth/me").json()["user"]["role"] == "engineer"


def test_last_admin_cannot_be_demoted(tmp_path) -> None:
    client = client_with_identity(TestClient(create_app(tmp_path / "auth.sqlite3")), 350, Role.ADMIN)
    assert client.put("/api/v1/team/members/350/role", json={"role": "viewer"}).status_code == 409


def test_dataset_and_job_resources_are_owner_scoped(tmp_path) -> None:
    app = create_app(tmp_path / "auth.sqlite3")
    alice = client_with_identity(TestClient(app), 451, Role.ENGINEER)
    bob = client_with_identity(TestClient(app), 452, Role.ENGINEER)
    uploaded = alice.post("/api/v1/datasets", files={"file": ("events.json", b'{"event":"private"}', "application/json")})
    dataset_id = uploaded.json()["dataset_id"]
    assert bob.get(f"/api/v1/datasets/{dataset_id}/validation").status_code == 404


def test_production_cookie_requires_https_and_has_secure_attributes(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("CLOUDRCA_PROFILE", "production")
    monkeypatch.setenv("ROOTTRACE_SESSION_SECRET", "a" * 64)
    monkeypatch.setenv("ROOTTRACE_COOKIE_SECURE", "true")
    monkeypatch.setenv("GITHUB_CLIENT_ID", "client-id-test")
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", "secret-test")
    monkeypatch.setenv("GITHUB_REDIRECT_URI", "https://roottrace.example/auth/github/callback")
    client = TestClient(create_app(tmp_path / "auth.sqlite3"), base_url="https://roottrace.example", follow_redirects=False)
    response = client.get("/auth/github")
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie


def test_role_escalation_and_cross_user_resource_access_are_denied(tmp_path) -> None:
    app = create_app(tmp_path / "auth.sqlite3")
    alice = client_with_identity(TestClient(app), 401, Role.ENGINEER)
    bob = client_with_identity(TestClient(app), 402, Role.ENGINEER)
    admin = client_with_identity(TestClient(app), 403, Role.ADMIN)
    job = alice.post("/api/v1/analysis-jobs", json={}).json()
    assert bob.get(f"/api/v1/analysis-jobs/{job['job_id']}").status_code == 404
    assert bob.post(f"/api/v1/analysis-jobs/{job['job_id']}/cancel").status_code == 404
    assert alice.put("/api/v1/team/members/401/role", json={"role": "admin"}).status_code == 403
    assert admin.put("/api/v1/team/members/401/role", json={"role": "owner"}).status_code == 422


def test_logout_requires_csrf(tmp_path) -> None:
    client = client_with_identity(TestClient(create_app(tmp_path / "auth.sqlite3")), 501, Role.VIEWER)
    assert client.post("/auth/logout", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert client.get("/auth/me").status_code == 200
