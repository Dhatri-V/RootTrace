"""GitHub OAuth identity and revocable server-side sessions."""

from __future__ import annotations

import hashlib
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
    role: Role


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


def session_max_age() -> int:
    try:
        value = int(os.getenv("ROOTTRACE_SESSION_TTL_SECONDS", "28800"))
    except ValueError:
        raise RuntimeError("ROOTTRACE_SESSION_TTL_SECONDS must be an integer") from None
    if not 300 <= value <= 604800:
        raise RuntimeError("ROOTTRACE_SESSION_TTL_SECONDS must be between 300 and 604800")
    return value


def validate_production_config() -> tuple[str, bool]:
    production = os.getenv("CLOUDRCA_PROFILE", "development") == "production"
    secret = os.getenv("ROOTTRACE_SESSION_SECRET", "")
    secure_cookie = os.getenv("ROOTTRACE_COOKIE_SECURE", "true" if production else "false").lower() == "true"
    if production:
        required = (
            "GITHUB_CLIENT_ID",
            "GITHUB_CLIENT_SECRET",
            "GITHUB_REDIRECT_URI",
            "ROOTTRACE_SESSION_SECRET",
            "ROOTTRACE_ALLOWED_ORIGINS",
        )
        missing = [name for name in required if not os.getenv(name)]
        if missing:
            raise RuntimeError(f"production authentication configuration is missing: {', '.join(missing)}")
        if len(secret.encode()) < 32:
            raise RuntimeError("ROOTTRACE_SESSION_SECRET must contain at least 32 bytes in production")
        callback = urllib.parse.urlparse(os.environ["GITHUB_REDIRECT_URI"])
        if callback.scheme != "https" or not callback.netloc or callback.path != "/auth/github/callback":
            raise RuntimeError("GITHUB_REDIRECT_URI must be an HTTPS /auth/github/callback URL in production")
        if not secure_cookie:
            raise RuntimeError("ROOTTRACE_COOKIE_SECURE must be true in production")
        origins = [item.strip() for item in os.environ["ROOTTRACE_ALLOWED_ORIGINS"].split(",") if item.strip()]
        for origin in origins:
            parsed_origin = urllib.parse.urlparse(origin)
            if (
                parsed_origin.scheme != "https"
                or not parsed_origin.netloc
                or parsed_origin.path
                or parsed_origin.query
                or parsed_origin.fragment
                or parsed_origin.username
            ):
                raise RuntimeError("ROOTTRACE_ALLOWED_ORIGINS must contain HTTPS origins only")
        callback_origin = f"{callback.scheme}://{callback.netloc}"
        if callback_origin not in origins:
            raise RuntimeError("GITHUB_REDIRECT_URI origin must be listed in ROOTTRACE_ALLOWED_ORIGINS")
    if not secret:
        secret = secrets.token_urlsafe(48)
    session_max_age()
    return secret, secure_cookie


class AuthRepository:
    def __init__(self, engine: Engine) -> None:
        self.engine = engine
        metadata.create_all(engine)

    def upsert_identity(self, profile: dict[str, Any]) -> Principal:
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
                admins = {
                    item.strip() for item in os.getenv("ROOTTRACE_GITHUB_ADMIN_IDS", "").split(",") if item.strip()
                }
                role = "admin" if key in admins else "viewer"
                connection.execute(insert(members).values(github_id=key, role=role, updated_by=None, updated_at=now))
        return Principal(key, login, name, Role[str(role).upper()])

    def principal(self, github_id: str) -> Principal | None:
        with self.engine.connect() as connection:
            row = connection.execute(
                select(users, members.c.role)
                .join(members, users.c.github_id == members.c.github_id)
                .where(users.c.github_id == github_id)
            ).first()
        if row is None:
            return None
        return Principal(str(row.github_id), str(row.login), row.name, Role[str(row.role).upper()])

    def issue_session(self, github_id: str) -> tuple[str, str]:
        session_id, token = secrets.token_urlsafe(24), secrets.token_urlsafe(32)
        expires = (datetime.now(UTC) + timedelta(seconds=session_max_age())).isoformat()
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        with self.engine.begin() as connection:
            connection.execute(sessions.delete().where(sessions.c.expires_at <= datetime.now(UTC).isoformat()))
            connection.execute(
                insert(sessions).values(
                    session_id=session_id, github_id=github_id, token_hash=token_hash, expires_at=expires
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
        try:
            expiry = datetime.fromisoformat(str(row.expires_at))
            return (
                expiry.tzinfo is not None
                and secrets.compare_digest(supplied, str(row.token_hash))
                and expiry > datetime.now(UTC)
            )
        except ValueError:
            return False

    def revoke_session(self, session_id: str) -> None:
        with self.engine.begin() as connection:
            connection.execute(sessions.delete().where(sessions.c.session_id == session_id))


def signed_in(request: Request) -> Principal:
    github_id, session_id, token = (request.session.get(key) for key in ("github_id", "session_id", "session_token"))
    if not isinstance(github_id, str) or not isinstance(session_id, str) or not isinstance(token, str):
        raise HTTPException(status_code=401, detail="authentication required")
    if not github_id or not session_id or not token:
        raise HTTPException(status_code=401, detail="authentication required")
    repository: AuthRepository = request.app.state.auth_repository
    if not repository.session_valid(session_id, token, github_id):
        request.session.clear()
        raise HTTPException(status_code=401, detail="session is no longer valid")
    principal = repository.principal(github_id)
    if principal is None:
        request.session.clear()
        raise HTTPException(status_code=401, detail="session is no longer valid")
    return principal


def authorize(request: Request, minimum: Role = Role.VIEWER) -> Principal:
    principal = signed_in(request)
    if principal.role < minimum:
        raise HTTPException(status_code=403, detail="insufficient role")
    if minimum > Role.VIEWER:
        expected, supplied = request.session.get("csrf_token"), request.headers.get("x-csrf-token")
        if not isinstance(expected, str) or not supplied or not secrets.compare_digest(expected, supplied):
            raise HTTPException(status_code=403, detail="CSRF validation failed")
    return principal


def github_authorize_url(state: str, redirect_uri: str) -> str:
    query = urllib.parse.urlencode(
        {
            "client_id": os.environ["GITHUB_CLIENT_ID"],
            "redirect_uri": redirect_uri,
            "scope": "read:user",
            "state": state,
        }
    )
    return f"https://github.com/login/oauth/authorize?{query}"


def github_profile(code: str, redirect_uri: str) -> dict[str, Any]:
    payload = urllib.parse.urlencode(
        {
            "client_id": os.environ["GITHUB_CLIENT_ID"],
            "client_secret": os.environ["GITHUB_CLIENT_SECRET"],
            "code": code,
            "redirect_uri": redirect_uri,
        }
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
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "RootTrace",
            },
        )
        with urllib.request.urlopen(profile_request, timeout=10) as response:
            profile = json.loads(response.read())
        if (
            not isinstance(profile, dict)
            or not isinstance(profile.get("id"), int)
            or isinstance(profile.get("id"), bool)
            or not isinstance(profile.get("login"), str)
        ):
            raise ValueError("GitHub profile response was invalid")
        return profile
    except (urllib.error.URLError, TimeoutError, ValueError, json.JSONDecodeError) as error:
        raise HTTPException(status_code=502, detail="GitHub authentication failed") from error
