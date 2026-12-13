from __future__ import annotations

import logging
import math
import os
import sqlite3
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from threading import Condition, Lock

from fastapi import FastAPI

LAB_ROOT = Path(__file__).resolve().parents[1]
LAB_DATA_ROOT = LAB_ROOT / "data"
DATABASE_PATH = Path(
    os.getenv("DATABASE_PATH", str(LAB_DATA_ROOT / "microservices_lab.sqlite3"))
).expanduser()
INITIALIZATION_SQL = LAB_ROOT / "init.sql"
SQLITE_BUSY_TIMEOUT_SECONDS = 10.0
MAX_DATABASE_POOL_SIZE = 32
MAX_DATABASE_POOL_ACQUIRE_TIMEOUT_SECONDS = 30.0
SERVICE_NAME = os.getenv("SERVICE_NAME", "microservices-lab")
_pool_logger = logging.getLogger(SERVICE_NAME)


def _resolve_database_path(database_path: Path | str | None = None) -> Path:
    configured_path = DATABASE_PATH if database_path is None else database_path
    try:
        lab_root = LAB_ROOT.resolve(strict=False)
        if LAB_DATA_ROOT.is_symlink():
            raise ValueError("the dedicated lab data directory must not be a symlink")
        expected_data_root = lab_root / "data"
        data_root = LAB_DATA_ROOT.resolve(strict=False)
        resolved_path = Path(configured_path).expanduser().resolve(strict=False)
    except (OSError, RuntimeError) as error:
        raise ValueError(f"DATABASE_PATH cannot be resolved: {configured_path}") from error
    if data_root != expected_data_root:
        raise ValueError(
            f"the dedicated lab data directory must resolve to {expected_data_root}"
        )
    if resolved_path == data_root or data_root not in resolved_path.parents:
        raise ValueError(
            f"DATABASE_PATH must resolve inside the dedicated lab data directory: {resolved_path}"
        )
    return resolved_path


def _positive_integer_setting(name: str, default: int, maximum: int) -> int:
    value = os.getenv(name, str(default))
    try:
        parsed = int(value)
    except ValueError as error:
        raise ValueError(f"{name} must be an integer") from error
    if not 1 <= parsed <= maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return parsed


def _positive_timeout_setting(name: str, default: float, maximum: float) -> float:
    value = os.getenv(name, str(default))
    try:
        parsed = float(value)
    except ValueError as error:
        raise ValueError(f"{name} must be a number of seconds") from error
    if not math.isfinite(parsed) or not 0 < parsed <= maximum:
        raise ValueError(f"{name} must be greater than 0 and no more than {maximum} seconds")
    return parsed


DATABASE_POOL_SIZE = _positive_integer_setting("DATABASE_POOL_SIZE", 5, MAX_DATABASE_POOL_SIZE)
DATABASE_POOL_ACQUIRE_TIMEOUT = _positive_timeout_setting(
    "DATABASE_POOL_ACQUIRE_TIMEOUT",
    1.0,
    MAX_DATABASE_POOL_ACQUIRE_TIMEOUT_SECONDS,
)


class DatabasePoolExhausted(sqlite3.OperationalError):
    """Raised when a service cannot acquire a pooled SQLite connection in time."""


class SQLiteConnectionPool:
    def __init__(
        self,
        database_path: Path,
        max_size: int,
        acquire_timeout: float,
    ) -> None:
        if not 1 <= max_size <= MAX_DATABASE_POOL_SIZE:
            raise ValueError(f"max_size must be between 1 and {MAX_DATABASE_POOL_SIZE}")
        if (
            not math.isfinite(acquire_timeout)
            or not 0 < acquire_timeout <= MAX_DATABASE_POOL_ACQUIRE_TIMEOUT_SECONDS
        ):
            raise ValueError(
                "acquire_timeout must be greater than 0 and no more than "
                f"{MAX_DATABASE_POOL_ACQUIRE_TIMEOUT_SECONDS} seconds"
            )
        self.database_path = _resolve_database_path(database_path)
        self.max_size = max_size
        self.acquire_timeout = acquire_timeout
        self._condition = Condition()
        self._idle: list[sqlite3.Connection] = []
        self._checked_out_connections: set[int] = set()
        self._total = 0
        self._checked_out = 0
        self._waiters = 0
        self._timeouts = 0
        self._closed = False

    def metrics(self) -> dict[str, int]:
        with self._condition:
            return {
                "db_pool_size": self.max_size,
                "db_pool_checked_out": self._checked_out,
                "db_pool_overflow": 0,
                "pool_waiters": self._waiters,
                "pool_timeouts": self._timeouts,
            }

    def _log_snapshot(self) -> None:
        _pool_logger.info("database_pool_snapshot", extra={"event_fields": self.metrics()})

    def _create_connection(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path,
            timeout=SQLITE_BUSY_TIMEOUT_SECONDS,
            check_same_thread=False,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
        except BaseException:
            connection.close()
            raise
        return connection

    def acquire(self, timeout: float | None = None) -> sqlite3.Connection:
        wait_timeout = self.acquire_timeout if timeout is None else timeout
        if not math.isfinite(wait_timeout) or wait_timeout < 0:
            raise ValueError("timeout must be a finite non-negative number of seconds")
        deadline = time.monotonic() + wait_timeout
        connection: sqlite3.Connection | None = None
        create_connection = False
        became_full = False
        timed_out = False

        while True:
            with self._condition:
                if self._closed:
                    raise RuntimeError("database connection pool is closed")
                if self._idle:
                    connection = self._idle.pop()
                    self._checked_out += 1
                    self._checked_out_connections.add(id(connection))
                    became_full = self._checked_out == self.max_size
                    break
                if self._total < self.max_size:
                    self._total += 1
                    self._checked_out += 1
                    create_connection = True
                    became_full = self._checked_out == self.max_size
                    break

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._timeouts += 1
                    timed_out = True
                    break
                self._waiters += 1
                try:
                    self._condition.wait(remaining)
                finally:
                    self._waiters -= 1

        if timed_out:
            self._log_snapshot()
            raise DatabasePoolExhausted(
                f"database connection pool exhausted after {wait_timeout:.3f}s"
            )

        if create_connection:
            try:
                connection = self._create_connection()
            except BaseException:
                with self._condition:
                    self._total -= 1
                    self._checked_out -= 1
                    self._condition.notify()
                raise
            with self._condition:
                self._checked_out_connections.add(id(connection))

        if connection is None:
            raise RuntimeError("database connection pool failed to provide a connection")
        if became_full:
            self._log_snapshot()
        return connection

    def _discard(self, connection: sqlite3.Connection) -> None:
        with self._condition:
            if id(connection) not in self._checked_out_connections:
                raise RuntimeError("database connection is not checked out from this pool")
            self._checked_out_connections.remove(id(connection))
            self._checked_out -= 1
            self._total -= 1
            self._condition.notify()
        try:
            connection.close()
        except sqlite3.Error:
            _pool_logger.exception("database_pool_connection_close_failed")

    def release(self, connection: sqlite3.Connection) -> None:
        with self._condition:
            if id(connection) not in self._checked_out_connections:
                raise RuntimeError("database connection is not checked out from this pool")
        try:
            if connection.in_transaction:
                connection.rollback()
        except sqlite3.Error:
            _pool_logger.exception("database_pool_connection_reset_failed")
            self._discard(connection)
            return

        close_connection = False
        with self._condition:
            if id(connection) not in self._checked_out_connections:
                raise RuntimeError("database connection was released more than once")
            self._checked_out_connections.remove(id(connection))
            was_full = self._checked_out == self.max_size
            self._checked_out -= 1
            if self._closed:
                self._total -= 1
                close_connection = True
            else:
                self._idle.append(connection)
                self._condition.notify()
        if close_connection:
            try:
                connection.close()
            except sqlite3.Error:
                _pool_logger.exception("database_pool_connection_close_failed")
        elif was_full:
            self._log_snapshot()

    def close(self) -> None:
        with self._condition:
            if self._checked_out:
                raise RuntimeError("cannot close a database pool with checked-out connections")
            self._closed = True
            idle_connections = self._idle
            self._idle = []
            self._total = 0
            self._condition.notify_all()

        for connection in idle_connections:
            try:
                connection.close()
            except sqlite3.Error:
                _pool_logger.exception("database_pool_connection_close_failed")


_pool_lock = Lock()
_connection_pool: SQLiteConnectionPool | None = None
_connection_pool_key: tuple[Path, int, float] | None = None


def get_connection_pool() -> SQLiteConnectionPool:
    global _connection_pool, _connection_pool_key
    key = (
        _resolve_database_path(DATABASE_PATH),
        DATABASE_POOL_SIZE,
        DATABASE_POOL_ACQUIRE_TIMEOUT,
    )
    with _pool_lock:
        if _connection_pool is None or _connection_pool_key != key:
            if _connection_pool is not None:
                _connection_pool.close()
            _connection_pool = SQLiteConnectionPool(*key)
            _connection_pool_key = key
        return _connection_pool


def dispose_connection_pool() -> None:
    global _connection_pool, _connection_pool_key
    with _pool_lock:
        if _connection_pool is not None:
            _connection_pool.close()
            _connection_pool = None
            _connection_pool_key = None


@contextmanager
def database_connection() -> Iterator[sqlite3.Connection]:
    pool = get_connection_pool()
    connection = pool.acquire()
    try:
        yield connection
        connection.commit()
    except BaseException:
        try:
            connection.rollback()
        except sqlite3.Error:
            _pool_logger.exception("database_connection_rollback_failed")
        raise
    finally:
        pool.release(connection)


def initialize_database() -> None:
    database_path = _resolve_database_path(DATABASE_PATH)
    database_path.parent.mkdir(parents=True, exist_ok=True)
    with database_connection() as connection:
        connection.executescript(INITIALIZATION_SQL.read_text(encoding="utf-8"))


@asynccontextmanager
async def database_lifespan(_: FastAPI) -> AsyncIterator[None]:
    initialize_database()
    try:
        yield
    finally:
        from common.database_faults import pool_fault_controller

        try:
            pool_fault_controller.release_all()
        finally:
            dispose_connection_pool()
