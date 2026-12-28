"""GitHub OAuth identity, signed sessions, and persistent team roles."""

from __future__ import annotations

import json
import os
import secrets
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import IntEnum
from typing import Any

from fastapi import HTTPException, Request
from sqlalchemy import Column, Engine, MetaData, String, Table, insert, select, update


class Role(IntEnum):
    VIEWER = 1
    ENGINEER = 2
    ADMIN = 3


@dataclass(frozen=True)
class Principal:
    github_id: str
    login: str
    name: str | None
    avatar_url: str | None
    role: Role

    def as_dict(self) -> dict[str, str | None]:
        return {"github_id": self.github_id, "login": self.login, "name": self.name, "avatar_url": self.avatar_url, "role": self.role.name.lower()}


metadata = MetaData()
users = Table(
    "auth_users", metadata, Column("github_id", String, primary_key=True), Column("login", String, nullable=False),
    Column("name", String), Column("avatar_url", String), Column("updated_at", String, nullable=False),
)
sessions = Table(
    "auth_sessions", metadata, Column("session_id", String, primary_key=True), Column("github_id", String, nullable=False),
    Column("expires_at", String, nullable=False),
)
members = Table(
    "team_members", metadata, Column("github_id", String, primary_key=True), Column("role", String, nullable=False),
    Column("updated_by", String), Column("updated_at", String, nullable=False),
)


class AuthRepository:
    """One persistent RootTrace team. Role assignment is always server-owned."""

    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        metadata.create_all(engine)

    def upsert_identity(self, profile: dict[str, Any]) -> Principal:
        github_id = str(profile["id"])
        login = str(profile["login"])
        now = datetime.now(UTC).isoformat()
        values = {
            "github_id": github_id, "login": login,
            "name": str(profile["name"]) if profile.get("name") else None,
            "avatar_url": str(profile["avatar_url"]) if profile.get("avatar_url") else None, "updated_at": now,
        }
        with self.engine.begin() as connection:
            existing = connection.execute(select(users.c.github_id).where(users.c.github_id == github_id)).first()
            if existing:
                connection.execute(update(users).where(users.c.github_id == github_id).values(**values))
            else:
                connection.execute(insert(users).values(**values))
            role = connection.execute(select(members.c.role).where(members.c.github_id == github_id)).scalar_one_or_none()
            if role is None:
                bootstrap = {item.strip() for item in os.getenv("ROOTTRACE_GITHUB_ADMIN_IDS", "").split(",") if item.strip()}
                role = Role.ADMIN.name.lower() if github_id in bootstrap else Role.VIEWER.name.lower()
                connection.execute(insert(members).values(github_id=github_id, role=role, updated_by=None, updated_at=now))
        return Principal(github_id, login, values["name"], values["avatar_url"], Role[role.upper()])

    def principal(self, github_id: str) -> Principal | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(users, members.c.role).join(members, users.c.github_id == members.c.github_id).where(users.c.github_id == github_id)
            ).first()
        if row is None:
            return None
        return Principal(str(row.github_id), str(row.login), row.name, row.avatar_url, Role[str(row.role).upper()])

    def issue_session(self, github_id: str) -> str:
        session_id = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        expires_at = (now + timedelta(seconds=session_max_age())).isoformat()
        with self.engine.begin() as connection:
            connection.execute(sessions.delete().where(sessions.c.expires_at <= now.isoformat()))
            connection.execute(insert(sessions).values(session_id=session_id, github_id=github_id, expires_at=expires_at))
        return session_id

    def session_valid(self, session_id: str, github_id: str) -> bool:
        with self.engine.connect() as connection:
            expiry = connection.execute(
                select(sessions.c.expires_at).where(sessions.c.session_id == session_id, sessions.c.github_id == github_id)
            ).scalar_one_or_none()
        return expiry is not None and datetime.fromisoformat(str(expiry)) > datetime.now(UTC)

    def revoke_session(self, session_id: str) -> None:
        with self.engine.begin() as connection:
            connection.execute(sessions.delete().where(sessions.c.session_id == session_id))

    def list_members(self) -> list[dict[str, str | None]]:
        with self.engine.connect() as connection:
            rows = connection.execute(select(users, members.c.role).join(members, users.c.github_id == members.c.github_id).order_by(users.c.login)).all()
        return [Principal(str(row.github_id), str(row.login), row.name, row.avatar_url, Role[str(row.role).upper()]).as_dict() for row in rows]

    def set_role(self, github_id: str, role: Role, actor_id: str) -> Principal | None:
        now = datetime.now(UTC).isoformat()
        with self.engine.begin() as connection:
            exists = connection.execute(select(users.c.github_id).where(users.c.github_id == github_id)).first()
            if exists is None:
                return None
            current_role: str = connection.execute(select(members.c.role).where(members.c.github_id == github_id)).scalar_one()
            if current_role == Role.ADMIN.name.lower() and role < Role.ADMIN:
                admin_ids = connection.execute(
                    select(members.c.github_id).where(members.c.role == Role.ADMIN.name.lower()).with_for_update()
                ).all()
                if len(admin_ids) <= 1:
                    raise ValueError("the team must keep at least one admin")
            connection.execute(update(members).where(members.c.github_id == github_id).values(role=role.name.lower(), updated_by=actor_id, updated_at=now))
        return self.principal(github_id)


def signed_in(request: Request) -> Principal:
    github_id = request.session.get("github_id")
    session_id = request.session.get("session_id")
    if not isinstance(github_id, str) or not isinstance(session_id, str):
        raise HTTPException(status_code=401, detail="authentication required")
    if not request.app.state.auth_repository.session_valid(session_id, github_id):
        request.session.clear()
        raise HTTPException(status_code=401, detail="session is no longer valid")
    principal = request.app.state.auth_repository.principal(github_id)
    if principal is None:
        request.session.clear()
        raise HTTPException(status_code=401, detail="session is no longer valid")
    return principal


def authorize(request: Request, minimum: Role = Role.VIEWER) -> Principal:
    principal = signed_in(request)
    if principal.role < minimum:
        raise HTTPException(status_code=403, detail="insufficient role")
    if minimum > Role.VIEWER:
        expected = request.session.get("csrf_token")
        supplied = request.headers.get("x-csrf-token")
        if not isinstance(expected, str) or not supplied or not secrets.compare_digest(expected, supplied):
            raise HTTPException(status_code=403, detail="CSRF validation failed")
    return principal


def github_authorize_url(state: str, redirect_uri: str) -> str:
    query = urllib.parse.urlencode({"client_id": os.environ["GITHUB_CLIENT_ID"], "redirect_uri": redirect_uri, "scope": "read:user", "state": state})
    return f"https://github.com/login/oauth/authorize?{query}"


def github_profile(code: str, redirect_uri: str) -> dict[str, Any]:
    payload = urllib.parse.urlencode({
        "client_id": os.environ["GITHUB_CLIENT_ID"], "client_secret": os.environ["GITHUB_CLIENT_SECRET"],
        "code": code, "redirect_uri": redirect_uri,
    }).encode()
    request = urllib.request.Request("https://github.com/login/oauth/access_token", data=payload, headers={"Accept": "application/json", "User-Agent": "RootTrace"})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            token_data = json.loads(response.read())
        if not isinstance(token_data, dict):
            raise ValueError("token exchange failed")
        token = token_data.get("access_token")
        if not isinstance(token, str) or not token:
            raise ValueError("token exchange failed")
        profile_request = urllib.request.Request("https://api.github.com/user", headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json", "User-Agent": "RootTrace"})
        with urllib.request.urlopen(profile_request, timeout=10) as response:
            profile = json.loads(response.read())
        if not isinstance(profile, dict) or not isinstance(profile.get("id"), int) or not isinstance(profile.get("login"), str):
            raise ValueError("GitHub profile response was invalid")
        return profile
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=502, detail="GitHub authentication failed") from error


def session_max_age() -> int:
    try:
        value = int(os.getenv("ROOTTRACE_SESSION_TTL_SECONDS", "28800"))
    except ValueError:
        raise RuntimeError("ROOTTRACE_SESSION_TTL_SECONDS must be an integer") from None
    if not 300 <= value <= 604800:
        raise RuntimeError("ROOTTRACE_SESSION_TTL_SECONDS must be between 300 and 604800")
    return value
