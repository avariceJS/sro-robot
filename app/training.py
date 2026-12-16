"""Isolated training workspace. No live session material enters its database."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import lru_cache
from hashlib import sha256
import hmac
import os
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import make_url
from starlette.requests import Request
from starlette.responses import PlainTextResponse, RedirectResponse

from sro_robot.config import _read_private_env

from .settings import settings

COOKIE = "office_test"
OFFSET = 1_000_000_000
_active = ContextVar("office_training", default=False)
active = _active.get


def _allowed_id() -> int | None:
    raw = os.environ.get("SRO_TRAINING_EMPLOYEE_ID", "")
    if raw.isascii() and raw.isdecimal() and len(raw) <= 9 and raw[0] != "0":
        return int(raw)
    return None


def permits(user_id) -> bool:
    return type(user_id) is int and 0 < user_id < OFFSET and (settings.debug or user_id == _allowed_id())


def database_url():
    url = make_url(settings.database_url)
    if (url.get_backend_name() != "postgresql" or url.host not in ("127.0.0.1", "localhost", "::1")
            or url.query or not url.database or url.database.startswith("office_test_")):
        raise RuntimeError("Training requires a separate loopback database")
    identity = url.database
    if not settings.debug:
        employee_id = _allowed_id()
        path = os.environ.get("SRO_TRAINING_PASSWORD_FILE", "")
        if not employee_id or not Path(path).is_absolute() or url.username == "sro_practice":
            raise RuntimeError("Training is not configured")
        password = (_read_private_env(Path(path)) or "").strip()
        if not password:
            raise RuntimeError("Training credential unavailable")
        url = url.set(username="sro_practice", password=password)
        identity += f":{employee_id}"
    suffix = sha256(identity.encode()).hexdigest()[:16]
    return url.set(database="office_test_" + suffix)


def directory():
    return settings.upload_dir.parent / database_url().database


def database_key():
    url = database_url()
    return sha256(f"{url.host}:{url.port}/{url.database}".encode()).digest()


def enabled():
    if not settings.debug and _allowed_id() is None:
        return False
    try:
        return (directory() / ".enabled").read_bytes() == database_key()
    except (RuntimeError, OSError, ValueError):
        return False


def available(user_id):
    return permits(user_id) and enabled()


def mode_cookie(session):
    # The production selector cannot be carried across logins or employees.
    if settings.debug:
        return "1"
    token = session.get("session_token")
    if not isinstance(token, str) or not token:
        return None
    data = f"office-test:{session.get('user_id')}:{token}".encode()
    return hmac.digest(settings.secret_key.encode(), data, "sha256").hex()


def upload_dir():
    return directory() if active() else settings.upload_dir


@lru_cache(maxsize=1)
def _engine():
    from .db.base import _create_database_engine
    return _create_database_engine(database_url(), pool_size=3, max_overflow=2,
                                   enforce_role_policy=not settings.debug)


@contextmanager
def session():
    from .db.base import SessionLocal
    from .db.schema import EXPECTED_SCHEMA_REVISION
    if not enabled():
        raise RuntimeError("Training is not provisioned")
    with SessionLocal(bind=_engine(), info={"training": True}) as db:
        if db.scalar(text("SELECT current_database()")) != database_url().database:
            raise RuntimeError("Training database mismatch")
        if db.execute(text("SELECT version_num FROM alembic_version")).scalar_one() != EXPECTED_SCHEMA_REVISION:
            raise RuntimeError("Training schema mismatch")
        yield db
        db.commit()


@contextmanager
def workspace():
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)


def employee(db, staff):
    from .db.models import User
    if not permits(staff.id):
        raise HTTPException(403, "Режим TEST недоступен.")
    if not db.info.get("training"):
        raise RuntimeError("Invalid training employee")
    actor_id = OFFSET + staff.id
    actor = db.get(User, actor_id)
    if actor is None:
        db.execute(insert(User).values(
            id=actor_id, login=f"test-{staff.id}", full_name=f"Сотрудник TEST {staff.id}",
            password_hash="!", sro_login="", is_active=True,
        ).on_conflict_do_nothing(index_elements=[User.id]))
        actor = db.get(User, actor_id)
    return actor


class WorkspaceMiddleware:
    """The mode cookie selects data only. Authorization always uses Office."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        path = scope["path"]
        if path in ("/login", "/logout", "/workspace-mode", "/healthz", "/readyz") or path.startswith("/static/"):
            return await self.app(scope, receive, send)
        mode = Request(scope).cookies.get(COOKIE)
        if mode is None:
            return await self.app(scope, receive, send)
        login = scope.get("session", {})
        if not login and scope["method"] == "GET":
            return await RedirectResponse("/login", status_code=303)(scope, receive, send)
        expected = mode_cookie(login)
        if (not permits(login.get("user_id")) or not expected or not mode.isascii()
                or not hmac.compare_digest(mode, expected)):
            return await PlainTextResponse("Режим TEST недоступен для этой сессии.", 403)(scope, receive, send)
        if not enabled():
            return await PlainTextResponse("TEST недоступен. Действие отменено.", 503)(scope, receive, send)
        with workspace():
            return await self.app(scope, receive, send)
