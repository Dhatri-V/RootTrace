"""Optional GitHub sign-in: verified identities, team roles and revocable server-side sessions."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import Column, Engine, MetaData, String, Table, delete, insert, select, update
from sqlalchemy.exc import IntegrityError
from starlette.middleware.sessions import SessionMiddleware

from .live_intake import app_for_key
from .settings import SettingsError

SESSION_COOKIE = "roottrace_session"
SESSION_LENGTH = timedelta(hours=8)
MIN_SECRET_CHARACTERS = 32
CALLBACK_PATH = "/auth/github/callback"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# Everything else needs a signed-in team member. Live logs and deployment records check their own key.
OPEN_PATHS = {
    "/", "/healthz", "/readyz", "/api/v1/logs", "/api/v1/deployments", "/auth/github", CALLBACK_PATH, "/auth/me", "/auth/logout",
}
# What a watcher needs to start an analysis, and nothing more.
WATCHER_PATHS = re.compile(r"/api/v1/datasets(/[^/]+/analysis)?")


class Role(IntEnum):
    PENDING = 0  # signed in, but an admin has not let them in yet
    VIEWER = 1
    ENGINEER = 2
    ADMIN = 3


@dataclass(frozen=True)
class Principal:
    github_id: str
    login: str
    name: str | None
    role: Role


@dataclass(frozen=True)
class LoginConfig:
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    session_secret: str = field(repr=False)
    admin_ids: frozenset[str]


class RoleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["pending", "viewer", "engineer", "admin"]


metadata = MetaData()
users = Table(
    "auth_users",
    metadata,
    Column("github_id", String, primary_key=True),
    Column("login", String, nullable=False),
    Column("name", String),
    Column("updated_at", String, nullable=False),
)
sessions = Table(
    "auth_sessions",
    metadata,
    Column("session_id", String, primary_key=True),
    Column("github_id", String, nullable=False),
    Column("token_hash", String, nullable=False),
    Column("expires_at", String, nullable=False),
)
members = Table(
    "team_members",
    metadata,
    Column("github_id", String, primary_key=True),
    Column("role", String, nullable=False),
    Column("updated_by", String),
    Column("updated_at", String, nullable=False),
)


def load_login(environ: Mapping[str, str]) -> LoginConfig | None:
    """Login stays off until a GitHub app is configured. A half-finished setup stops the server instead of leaving it open."""
    def value(name: str) -> str:
        return environ.get(name, "").strip()

    if not value("GITHUB_CLIENT_ID") and not value("GITHUB_CLIENT_SECRET"):
        return None
    names = ("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "GITHUB_REDIRECT_URI", "ROOTTRACE_SESSION_SECRET", "ROOTTRACE_GITHUB_ADMIN_IDS")
    missing = [name for name in names if not value(name)]
    if missing:
        raise SettingsError(f"GitHub sign-in also needs: {', '.join(missing)}")
    if len(value("ROOTTRACE_SESSION_SECRET")) < MIN_SECRET_CHARACTERS:
        raise SettingsError(f"ROOTTRACE_SESSION_SECRET needs at least {MIN_SECRET_CHARACTERS} characters")
    callback = urllib.parse.urlparse(value("GITHUB_REDIRECT_URI"))
    local = callback.scheme == "http" and callback.hostname in {"localhost", "127.0.0.1", "::1"}
    if not (local or callback.scheme == "https") or not callback.netloc or callback.path != CALLBACK_PATH or callback.query or callback.fragment:
        raise SettingsError(f"GITHUB_REDIRECT_URI must be an https address, or http on this computer, ending in {CALLBACK_PATH}")
    admin_ids = frozenset(item.strip() for item in value("ROOTTRACE_GITHUB_ADMIN_IDS").split(",") if item.strip())
    if not admin_ids or not all(item.isascii() and item.isdigit() for item in admin_ids):
        raise SettingsError("ROOTTRACE_GITHUB_ADMIN_IDS must be GitHub's account numbers, separated by commas")
    return LoginConfig(
        value("GITHUB_CLIENT_ID"), value("GITHUB_CLIENT_SECRET"), value("GITHUB_REDIRECT_URI"), value("ROOTTRACE_SESSION_SECRET"), admin_ids
    )


class AuthRepository:
    def __init__(self, engine: Engine, admin_ids: frozenset[str] = frozenset()) -> None:
        self.engine, self.admin_ids = engine, admin_ids
        metadata.create_all(engine)

    def upsert_identity(self, profile: dict[str, Any]) -> Principal:
        try:
            return self._upsert_identity(profile)
        except IntegrityError:  # the same person signed in from two browsers at once; the row exists now
            return self._upsert_identity(profile)

    def _upsert_identity(self, profile: dict[str, Any]) -> Principal:
        github_id, login = profile.get("id"), profile.get("login")
        if (
            not isinstance(github_id, int)
            or isinstance(github_id, bool)
            or github_id <= 0
            or not isinstance(login, str)
            or not login
        ):
            raise ValueError("verified GitHub profile is invalid")
        key, now = str(github_id), datetime.now(UTC).isoformat()
        name = profile.get("name") if isinstance(profile.get("name"), str) else None
        with self.engine.begin() as connection:
            exists = connection.execute(select(users.c.github_id).where(users.c.github_id == key)).first()
            values = {"github_id": key, "login": login, "name": name, "updated_at": now}
            if exists:
                connection.execute(update(users).where(users.c.github_id == key).values(**values))
            else:
                connection.execute(insert(users).values(**values))
            role = connection.execute(select(members.c.role).where(members.c.github_id == key)).scalar_one_or_none()
            if role is None:
                role = "admin" if key in self.admin_ids else "pending"
                connection.execute(insert(members).values(github_id=key, role=role, updated_by=None, updated_at=now))
            elif key in self.admin_ids and role != "admin":  # listed after their first sign-in
                role = "admin"
                connection.execute(update(members).where(members.c.github_id == key).values(role=role, updated_by=None, updated_at=now))
        return Principal(key, login, name, Role[str(role).upper()])

    def principal(self, github_id: str) -> Principal | None:
        return next((person for person in self.team(github_id)), None)

    def team(self, github_id: str | None = None) -> list[Principal]:
        query = select(users, members.c.role).join(members, users.c.github_id == members.c.github_id).order_by(users.c.login)
        if github_id is not None:
            query = query.where(users.c.github_id == github_id)
        with self.engine.connect() as connection:
            rows = connection.execute(query).all()
        return [Principal(str(row.github_id), str(row.login), row.name, Role[str(row.role).upper()]) for row in rows]

    def change_role(self, github_id: str, role: Role, actor: Principal) -> None:
        with self.engine.begin() as connection:
            changed = connection.execute(
                update(members)
                .where(members.c.github_id == github_id)
                .values(role=role.name.lower(), updated_by=actor.github_id, updated_at=datetime.now(UTC).isoformat())
            )
        if changed.rowcount == 0:
            raise KeyError(github_id)

    def issue_session(self, github_id: str) -> tuple[str, str]:
        session_id, token, now = secrets.token_urlsafe(24), secrets.token_urlsafe(32), datetime.now(UTC)
        with self.engine.begin() as connection:
            connection.execute(delete(sessions).where(sessions.c.expires_at <= now.isoformat()))
            connection.execute(
                insert(sessions).values(
                    session_id=session_id,
                    github_id=github_id,
                    token_hash=hashlib.sha256(token.encode()).hexdigest(),
                    expires_at=(now + SESSION_LENGTH).isoformat(),
                )
            )
        return session_id, token

    def session_valid(self, session_id: str, token: str, github_id: str) -> bool:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(sessions.c.token_hash, sessions.c.expires_at).where(
                    sessions.c.session_id == session_id, sessions.c.github_id == github_id
                )
            ).first()
        if row is None:
            return False
        supplied = hashlib.sha256(token.encode()).hexdigest()
        return secrets.compare_digest(supplied, str(row.token_hash)) and str(row.expires_at) > datetime.now(UTC).isoformat()

    def revoke_session(self, session_id: str) -> None:
        with self.engine.begin() as connection:
            connection.execute(delete(sessions).where(sessions.c.session_id == session_id))


def check_csrf(request: Request) -> None:
    expected, supplied = request.session.get("csrf_token"), request.headers.get("x-csrf-token", "")
    if not isinstance(expected, str) or not secrets.compare_digest(expected.encode(), supplied.encode()):
        raise HTTPException(status_code=403, detail="CSRF validation failed")


class Login:
    """Checks every request once a GitHub app is configured. Everyone on the team sees the same incidents."""

    def __init__(self, config: LoginConfig, engine: Engine, watcher_keys: Mapping[str, str]) -> None:
        self.config, self.watcher_keys = config, watcher_keys
        self.repository = AuthRepository(engine, config.admin_ids)

    def signed_in(self, request: Request) -> Principal:
        github_id, session_id, token = (request.session.get(key) for key in ("github_id", "session_id", "session_token"))
        if not isinstance(github_id, str) or not isinstance(session_id, str) or not isinstance(token, str):
            raise HTTPException(status_code=401, detail="Sign in first.")
        person = self.repository.principal(github_id) if self.repository.session_valid(session_id, token, github_id) else None
        if person is None:
            request.session.clear()
            raise HTTPException(status_code=401, detail="Your session has ended. Sign in again.")
        return person

    def authorize(self, request: Request, minimum: Role) -> Principal:
        person = self.signed_in(request)
        if person.role < minimum:
            waiting = person.role is Role.PENDING
            detail = "An admin has to let you in first." if waiting else f"This needs the {minimum.name.lower()} role."
            raise HTTPException(status_code=403, detail=detail)
        if request.method not in SAFE_METHODS:
            check_csrf(request)
        return person

    def guard(self, request: Request) -> None:
        path = request.url.path
        if path in OPEN_PATHS:
            return
        if (
            request.method == "POST"
            and WATCHER_PATHS.fullmatch(path)
            and app_for_key(self.watcher_keys, request.headers.get("x-api-key")) is not None
        ):
            return
        request.state.person = self.authorize(request, Role.VIEWER if request.method in SAFE_METHODS else Role.ENGINEER)

    def add_to(self, app: FastAPI) -> None:
        config, repository = self.config, self.repository
        app.add_middleware(
            SessionMiddleware,
            secret_key=config.session_secret,
            session_cookie=SESSION_COOKIE,
            max_age=int(SESSION_LENGTH.total_seconds()),
            same_site="lax",
            https_only=config.redirect_uri.startswith("https://"),
        )

        @app.get("/auth/github")
        def sign_in(request: Request, moved: bool = False) -> RedirectResponse:
            address = urllib.parse.urlparse(config.redirect_uri)
            if request.url.netloc != address.netloc and not moved:
                # localhost and 127.0.0.1 have separate cookies, so start where GitHub will send people back.
                return RedirectResponse(f"{address.scheme}://{address.netloc}/auth/github?moved=1", status_code=302)
            state = secrets.token_urlsafe(32)
            request.session.clear()
            request.session["oauth_state"] = state
            return RedirectResponse(github_authorize_url(config, state), status_code=302)

        @app.get(CALLBACK_PATH)
        def callback(request: Request, code: str = "", state: str = "") -> RedirectResponse:
            expected = request.session.get("oauth_state")
            request.session.clear()
            if not code or not isinstance(expected, str) or not secrets.compare_digest(expected.encode(), state.encode()):
                raise HTTPException(status_code=401, detail="GitHub sign-in was not completed")
            try:
                person = repository.upsert_identity(github_profile(config, code))
            except ValueError:
                raise HTTPException(status_code=502, detail="GitHub authentication failed") from None
            session_id, token = repository.issue_session(person.github_id)
            request.session.update({
                "github_id": person.github_id, "session_id": session_id, "session_token": token,
                "csrf_token": secrets.token_urlsafe(32),
            })
            return RedirectResponse("/app/", status_code=303)

        @app.get("/auth/me")
        def me(request: Request) -> dict[str, object]:
            return {"login_required": True, "user": _public(self.signed_in(request)), "csrf_token": request.session["csrf_token"]}

        @app.post("/auth/logout", status_code=204)
        def sign_out(request: Request) -> Response:
            self.signed_in(request)
            check_csrf(request)
            repository.revoke_session(request.session["session_id"])
            request.session.clear()
            return Response(status_code=204)

        @app.get("/api/v1/team/members")
        def team(request: Request) -> list[dict[str, str | None]]:
            self.authorize(request, Role.ADMIN)
            return [_public(person) for person in repository.team()]

        @app.put("/api/v1/team/members/{github_id}/role")
        def change_role(github_id: str, body: RoleChange, request: Request) -> dict[str, str | None]:
            actor, role = self.authorize(request, Role.ADMIN), Role[body.role.upper()]
            # Admins cannot demote themselves, so the team always keeps one.
            if role < Role.ADMIN and github_id in {actor.github_id, *config.admin_ids}:
                raise HTTPException(status_code=409, detail="This account must stay an admin.")
            try:
                repository.change_role(github_id, role, actor)
            except KeyError:
                raise HTTPException(status_code=404, detail="team member not found") from None
            return _public(next(iter(repository.team(github_id))))


def _public(person: Principal) -> dict[str, str | None]:
    return {"github_id": person.github_id, "login": person.login, "name": person.name, "role": person.role.name.lower()}


def acting_name(request: Request, typed: str) -> str:
    """Who to record for a decision: the verified GitHub account when login is on, otherwise the name they typed."""
    person: Principal | None = getattr(request.state, "person", None)
    return person.login if person else typed


def github_authorize_url(config: LoginConfig, state: str) -> str:
    query = urllib.parse.urlencode(
        {"client_id": config.client_id, "redirect_uri": config.redirect_uri, "scope": "read:user", "state": state}
    )
    return f"https://github.com/login/oauth/authorize?{query}"


def github_profile(config: LoginConfig, code: str) -> dict[str, Any]:
    """Exchange the one-time code and ask GitHub who it belongs to. GitHub's token is used once and never stored."""
    payload = urllib.parse.urlencode(
        {"client_id": config.client_id, "client_secret": config.client_secret, "code": code, "redirect_uri": config.redirect_uri}
    ).encode()
    request = urllib.request.Request(
        "https://github.com/login/oauth/access_token",
        data=payload,
        headers={"Accept": "application/json", "User-Agent": "RootTrace"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            token_data = json.loads(response.read())
        token = token_data.get("access_token") if isinstance(token_data, dict) else None
        if not isinstance(token, str) or not token:
            raise ValueError("token exchange failed")
        profile_request = urllib.request.Request(
            "https://api.github.com/user",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "RootTrace"},
        )
        with urllib.request.urlopen(profile_request, timeout=10) as response:
            profile = json.loads(response.read())
        if not isinstance(profile, dict):
            raise ValueError("GitHub profile response was invalid")
        return profile
    except (OSError, ValueError) as error:
        raise HTTPException(status_code=502, detail="GitHub authentication failed") from error
