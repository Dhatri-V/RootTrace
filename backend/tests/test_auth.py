"""Optional GitHub login: off by default, closed when on, shared incidents, and keys for log watchers."""

from __future__ import annotations

import base64
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from cloudrca_backend import auth
from cloudrca_backend.api import AnalysisResult, ArtifactKind, JobRepository, create_app
from cloudrca_backend.auth import SESSION_COOKIE, AuthRepository, LoginConfig, Role, load_login
from cloudrca_backend.dashboard import BackendClient, DashboardSettings
from cloudrca_backend.settings import SettingsError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner
from sqlalchemy import insert, update

ADMIN = 1001
SETTINGS = {
    "GITHUB_CLIENT_ID": "client", "GITHUB_CLIENT_SECRET": "github-secret-value",
    "GITHUB_REDIRECT_URI": "http://127.0.0.1:8000/auth/github/callback",
    "ROOTTRACE_SESSION_SECRET": "s" * 40, "ROOTTRACE_GITHUB_ADMIN_IDS": str(ADMIN),
}
KEYS = {"shop": "shop-test-key-0001"}
RECORD = b'{"cloudrca_record":"app.error","schema_version":"1.0","source":"t","event_id":"r1","timestamp":"2026-12-28T10:00:00Z","service":"orders","level":"ERROR","reported_by":"application","instance_id":"i","error_class":"ValueError","message":"failed"}\n'


def config(**changes: str) -> LoginConfig:
    loaded = load_login({**SETTINGS, **changes})
    assert loaded is not None
    return loaded


@pytest.fixture
def database(tmp_path: Path) -> Path:
    return tmp_path / "jobs.sqlite3"


@pytest.fixture
def app(database: Path) -> FastAPI:
    return create_app(database, lambda _payload: AnalysisResult(), ingest_keys=KEYS, login=config())


def person(app: FastAPI, database: Path, github_id: int, role: Role) -> TestClient:
    repository = AuthRepository(JobRepository(database).engine)
    member = repository.upsert_identity({"id": github_id, "login": f"user-{github_id}", "name": "Dhatri"})
    repository.change_role(member.github_id, role, member)
    session_id, token = repository.issue_session(member.github_id)
    session = {"github_id": member.github_id, "session_id": session_id, "session_token": token, "csrf_token": "csrf"}
    client = TestClient(app, headers={"X-CSRF-Token": "csrf"})
    client.cookies.set(SESSION_COOKIE, TimestampSigner("s" * 40).sign(base64.b64encode(json.dumps(session).encode())).decode())
    return client


def saved_incident(database: Path) -> str:
    """An incident from before the login existed, or from AWS: nobody in particular owns it."""
    repository = JobRepository(database)
    job = repository.create({})
    repository.save_artifact(job.job_id, ArtifactKind.REPORT, {"incident_id": "i1"})
    return repository.save_artifact(job.job_id, ArtifactKind.INCIDENT, {"incident_id": "i1"}).artifact_id


def test_login_is_off_until_it_is_set_up(database: Path) -> None:
    assert load_login({"GITHUB_REDIRECT_URI": SETTINGS["GITHUB_REDIRECT_URI"]}) is None
    client = TestClient(create_app(database))
    assert client.get("/auth/me").json() == {"login_required": False}
    assert client.get("/api/v1/incidents").status_code == 200


@pytest.mark.parametrize("change", [
    {"GITHUB_CLIENT_ID": ""}, {"GITHUB_CLIENT_SECRET": ""}, {"GITHUB_REDIRECT_URI": ""}, {"ROOTTRACE_GITHUB_ADMIN_IDS": " "},
    {"ROOTTRACE_GITHUB_ADMIN_IDS": "Dhatri-V"}, {"ROOTTRACE_SESSION_SECRET": "short-secret"},
    {"GITHUB_REDIRECT_URI": "http://roottrace.example/auth/github/callback"}, {"GITHUB_REDIRECT_URI": "https://roottrace.example/other"},
])
def test_an_unfinished_or_unsafe_setup_stops_the_server(change: dict[str, str]) -> None:
    with pytest.raises(SettingsError) as problem:
        load_login({**SETTINGS, **change})
    assert "github-secret-value" not in str(problem.value) and "short-secret" not in str(problem.value)


def test_secrets_are_not_shown_when_the_settings_are_printed() -> None:
    assert "github-secret-value" not in repr(config()) and "s" * 40 not in repr(config())


def test_every_api_route_is_closed_without_a_login(app: FastAPI) -> None:
    client = TestClient(app)
    assert client.get("/healthz").status_code == 200 and client.get("/ui/").status_code == 200
    checked = 0
    for path, methods in app.openapi()["paths"].items():
        if path in auth.OPEN_PATHS:
            continue
        for method in methods:
            answer = client.request(method, path.replace("{", "").replace("}", ""))
            assert answer.status_code == 401, (method, path, answer.status_code)
            checked += 1
    assert checked > 15


def test_the_whole_team_sees_old_and_aws_incidents(app: FastAPI, database: Path) -> None:
    incident = saved_incident(database)
    for number, role in ((ADMIN, Role.ADMIN), (2, Role.ENGINEER), (3, Role.VIEWER)):
        client = person(app, database, number, role)
        assert client.get("/api/v1/incidents").json()["total"] == 1
        assert client.get(f"/api/v1/incidents/{incident}").status_code == 200


def test_new_accounts_wait_for_an_admin_and_viewers_only_read(app: FastAPI, database: Path) -> None:
    saved_incident(database)
    assert AuthRepository(JobRepository(database).engine).upsert_identity({"id": 9, "login": "stranger"}).role is Role.PENDING
    waiting = person(app, database, 9, Role.PENDING)
    assert waiting.get("/auth/me").json()["user"]["role"] == "pending"
    assert waiting.get("/api/v1/incidents").status_code == 403
    viewer = person(app, database, 3, Role.VIEWER)
    assert viewer.post("/api/v1/analysis-jobs", json={}).status_code == 403
    assert viewer.post("/api/v1/incidents/x/rollback", json={"approver_name": "A", "version": "v1"}).status_code == 403
    assert viewer.get("/api/v1/team/members").status_code == 403


def test_decisions_record_the_verified_account_not_the_typed_name(app: FastAPI, database: Path) -> None:
    incident = saved_incident(database)
    engineer = person(app, database, 2, Role.ENGINEER)
    body = {"target": "root", "decision": "approved", "reviewer_name": "Somebody Else"}
    assert engineer.post(f"/api/v1/incidents/{incident}/reviews", json=body).json()["reviewer_name"] == "user-2"
    cleared = engineer.delete(f"/api/v1/incidents/{incident}/reviews?target=root&reviewer_name=Somebody")
    assert cleared.json()["reviewer_name"] == "user-2"


def test_changes_need_the_csrf_token(app: FastAPI, database: Path) -> None:
    engineer = person(app, database, 2, Role.ENGINEER)
    engineer.headers["X-CSRF-Token"] = "wrong"
    assert engineer.post("/api/v1/analysis-jobs", json={"payload": {}}).status_code == 403
    assert engineer.post("/auth/logout").status_code == 403
    assert engineer.get("/api/v1/incidents").status_code == 200


def test_a_watcher_key_starts_an_analysis_and_nothing_else(app: FastAPI) -> None:
    client = TestClient(app)
    for key, expected in (("wrong-key-wrong-key", 401), (KEYS["shop"], 201)):
        answer = client.post("/api/v1/datasets", files={"file": ("live.jsonl", RECORD)}, headers={"X-API-Key": key})
        assert answer.status_code == expected
    started = client.post(f"/api/v1/datasets/{answer.json()['dataset_id']}/analysis", headers={"X-API-Key": KEYS["shop"]})
    assert started.status_code == 202
    for method, path in (("GET", "/api/v1/incidents"), ("POST", "/api/v1/incidents/x/rollback"), ("POST", "/api/v1/analysis-jobs")):
        assert client.request(method, path, headers={"X-API-Key": KEYS["shop"]}).status_code == 401


def test_deployment_records_need_their_key_even_with_login_on(app: FastAPI) -> None:
    client = TestClient(app)
    record = {"service": "orders", "version": "v1", "commit": "abcdef0", "author": "A", "deployed_at": "2026-12-28T10:00:00Z", "files_changed": []}
    assert client.post("/api/v1/deployments", json=record).status_code == 401
    assert client.post("/api/v1/deployments", json=record, headers={"X-API-Key": KEYS["shop"]}).status_code == 200


def test_the_watch_scripts_send_their_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "examples" / "microservices-lab"))
    for name in [item for item in sys.modules if item == "scripts" or item.startswith("scripts.")]:
        monkeypatch.delitem(sys.modules, name)
    from scripts import watch_live  # type: ignore[attr-defined]

    sent: list[Any] = []

    def capture(request: Any, timeout: float) -> None:
        sent.append(request.get_header("X-api-key"))
        raise OSError("stop")

    monkeypatch.setattr(watch_live.urllib.request, "urlopen", capture)
    for key in ("", KEYS["shop"]):
        monkeypatch.setenv("ROOTTRACE_API_KEY", key)
        with pytest.raises(OSError):
            watch_live.start_analysis("http://127.0.0.1:9", [])
    assert sent == [None, KEYS["shop"]]


def test_github_sign_in_checks_state_and_starts_a_new_session(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "github_profile", lambda _config, _code: {"id": ADMIN, "login": "alice", "name": "Alice"})
    client = TestClient(app, base_url="http://127.0.0.1:8000", follow_redirects=False)
    assert client.get("/auth/github/callback?code=x&state=forged").status_code == 401
    state = client.get("/auth/github").headers["location"].split("state=", 1)[1]
    assert client.get("/auth/github/callback?code=x&state=forged").status_code == 401
    state = client.get("/auth/github").headers["location"].split("state=", 1)[1]
    done = client.get(f"/auth/github/callback?code=x&state={state}")
    assert done.status_code == 303 and "httponly" in done.headers["set-cookie"].lower() and "samesite=lax" in done.headers["set-cookie"].lower()
    identity = client.get("/auth/me").json()
    assert identity["user"]["login"] == "alice" and identity["user"]["role"] == "admin"
    assert client.get(f"/auth/github/callback?code=x&state={state}").status_code == 401  # a state works once


def test_sign_in_moves_to_the_address_github_returns_to(app: FastAPI) -> None:
    client = TestClient(app, base_url="http://localhost:8000", follow_redirects=False)
    moved = client.get("/auth/github").headers["location"]
    assert moved == "http://127.0.0.1:8000/auth/github?moved=1"
    behind_proxy = client.get("/auth/github?moved=1").headers["location"]  # never moves twice, so it cannot loop
    assert behind_proxy.startswith("https://github.com/login/oauth/authorize?")


def test_two_first_sign_ins_at_once_both_work(database: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    engine = JobRepository(database).engine
    slow, fast = AuthRepository(engine), AuthRepository(engine)
    original, calls = slow._upsert_identity, []

    def beaten(profile: dict[str, Any]) -> auth.Principal:
        calls.append(1)
        if len(calls) == 1:
            fast.upsert_identity(profile)
            with engine.begin() as connection:  # what the slower browser tries after reading "no user yet"
                connection.execute(insert(auth.users).values(github_id="7", login="seven", updated_at="now"))
        return original(profile)

    monkeypatch.setattr(slow, "_upsert_identity", beaten)
    assert slow.upsert_identity({"id": 7, "login": "seven"}).role is Role.PENDING and len(calls) == 2


def test_the_dashboard_links_to_the_address_browsers_use(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUDRCA_BACKEND_URL", "http://api:8000")
    monkeypatch.setenv("GITHUB_REDIRECT_URI", "http://localhost:8100/auth/github/callback")
    assert DashboardSettings.from_environment().public_url == "http://localhost:8100"
    monkeypatch.delenv("GITHUB_REDIRECT_URI")
    assert DashboardSettings.from_environment().public_url is None


def test_an_invalid_github_profile_creates_no_session(app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "github_profile", lambda _config, _code: {"id": "forged", "login": "alice"})
    client = TestClient(app, base_url="http://127.0.0.1:8000", follow_redirects=False)
    state = client.get("/auth/github").headers["location"].split("state=", 1)[1]
    assert client.get(f"/auth/github/callback?code=x&state={state}").status_code == 502
    assert client.get("/auth/me").status_code == 401


def test_the_cookie_is_secure_on_https(database: Path) -> None:
    app = create_app(database, login=config(GITHUB_REDIRECT_URI="https://roottrace.example/auth/github/callback"))
    answer = TestClient(app, base_url="https://roottrace.example", follow_redirects=False).get("/auth/github")
    assert "secure" in answer.headers["set-cookie"].lower()


def test_signed_out_expired_and_tampered_sessions_stop_working(app: FastAPI, database: Path) -> None:
    client = person(app, database, 2, Role.ENGINEER)
    cookie = client.cookies[SESSION_COOKIE]
    assert client.post("/auth/logout").status_code == 204
    client.cookies.set(SESSION_COOKIE, cookie)  # a copied cookie must not outlive the sign-out
    assert client.get("/api/v1/incidents").status_code == 401
    expired = person(app, database, 3, Role.VIEWER)
    with JobRepository(database).engine.begin() as connection:
        connection.execute(update(auth.sessions).values(expires_at=(datetime.now(UTC) - timedelta(seconds=1)).isoformat()))
    assert expired.get("/api/v1/incidents").status_code == 401
    forged = TestClient(app)
    forged.cookies.set(SESSION_COOKIE, "not-signed")
    assert forged.get("/api/v1/incidents").status_code == 401


def test_admins_manage_roles_and_the_team_keeps_an_admin(app: FastAPI, database: Path) -> None:
    admin = person(app, database, ADMIN, Role.ADMIN)
    engineer = person(app, database, 2, Role.PENDING)
    del admin.headers["X-CSRF-Token"]
    assert {item["login"] for item in admin.get("/api/v1/team/members").json()} == {f"user-{ADMIN}", "user-2"}  # reading needs no token
    admin.headers["X-CSRF-Token"] = "csrf"
    assert admin.put("/api/v1/team/members/2/role", json={"role": "engineer"}).json()["role"] == "engineer"
    assert engineer.get("/api/v1/incidents").status_code == 200
    assert admin.put(f"/api/v1/team/members/{ADMIN}/role", json={"role": "viewer"}).status_code == 409
    assert admin.put("/api/v1/team/members/2/role", json={"role": "owner"}).status_code == 422
    assert admin.put("/api/v1/team/members/404/role", json={"role": "viewer"}).status_code == 404
    assert engineer.put("/api/v1/team/members/2/role", json={"role": "admin"}).status_code == 403


def test_an_account_listed_later_becomes_admin_at_the_next_sign_in(database: Path) -> None:
    engine = JobRepository(database).engine
    assert AuthRepository(engine).upsert_identity({"id": 5, "login": "late"}).role is Role.PENDING
    assert AuthRepository(engine, frozenset({"5"})).upsert_identity({"id": 5, "login": "late"}).role is Role.ADMIN


def test_the_dashboard_passes_the_sign_in_on(monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[Any] = []

    class Answer:
        def __enter__(self) -> Answer:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"login_required": true, "user": {"role": "pending"}, "csrf_token": "token-1"}'

    def fake_urlopen(request: Any, timeout: float) -> Answer:
        requests.append(request)
        return Answer()

    monkeypatch.setattr("cloudrca_backend.dashboard.urlopen", fake_urlopen)
    client = BackendClient(DashboardSettings(), "cookie-value")
    assert client.access_problem() == "An admin has to let you in first."
    assert requests[0].get_header("Cookie") == f"{SESSION_COOKIE}=cookie-value"
    with pytest.raises(RuntimeError):  # this stub is not a job
        client.start_analysis("d1")
    assert requests[-1].get_method() == "POST" and requests[-1].get_header("X-csrf-token") == "token-1"
