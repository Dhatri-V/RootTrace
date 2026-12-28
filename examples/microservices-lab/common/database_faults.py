from __future__ import annotations

import ipaddress
import logging
import os
import sqlite3
from threading import Event, Lock, Thread
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from common.database import (
    LAB_DATA_ROOT,
    DatabasePoolExhausted,
    SQLiteConnectionPool,
    get_connection_pool,
)

MAX_POOL_FAULT_DURATION_SECONDS = 120
_SERVICE_NAME = os.getenv("SERVICE_NAME", "microservices-lab")
_logger = logging.getLogger(_SERVICE_NAME)


def _faults_enabled() -> bool:
    value = os.getenv("DATABASE_POOL_FAULTS_ENABLED", "false").strip().lower()
    if value in {"true", "1"}:
        return True
    if value in {"false", "0"}:
        return False
    raise ValueError("DATABASE_POOL_FAULTS_ENABLED must be true or false")


class PoolFaultRequest(BaseModel):
    fault_id: str = Field(pattern=r"^[0-9a-fA-F-]{36}$")
    duration_seconds: int = Field(strict=True, ge=1, le=MAX_POOL_FAULT_DURATION_SECONDS)


class _PoolFaultLease:
    def __init__(self, fault_id: str, duration_seconds: int) -> None:
        self.fault_id = fault_id
        self.duration_seconds = duration_seconds
        self.status = "starting"
        self.error: str | None = None
        self.connections: list[sqlite3.Connection] = []
        self.cancel = Event()
        self.thread: Thread | None = None


class PoolFaultController:
    def __init__(self) -> None:
        self._lock = Lock()
        self._leases: dict[str, _PoolFaultLease] = {}

    @staticmethod
    def _lab_database(pool: SQLiteConnectionPool) -> bool:
        path = pool.database_path.resolve(strict=False)
        data_root = LAB_DATA_ROOT.resolve(strict=False)
        return path != data_root and data_root in path.parents

    def _state(self, lease: _PoolFaultLease) -> dict[str, int | float | str]:
        pool = get_connection_pool()
        state: dict[str, int | float | str] = {
            "fault_id": lease.fault_id,
            "status": lease.status,
            "pool_size": pool.max_size,
            "acquire_timeout_seconds": pool.acquire_timeout,
        }
        if lease.error is not None:
            state["error"] = lease.error
        return state

    def start(self, fault_id: str, duration_seconds: int) -> dict[str, int | float | str]:
        try:
            normalized_id = str(UUID(fault_id))
        except ValueError as error:
            raise ValueError("fault_id must be a UUID") from error
        if not 1 <= duration_seconds <= MAX_POOL_FAULT_DURATION_SECONDS:
            raise ValueError(
                f"duration_seconds must be between 1 and {MAX_POOL_FAULT_DURATION_SECONDS}"
            )
        pool = get_connection_pool()

        with self._lock:
            self._leases = {
                lease_id: lease
                for lease_id, lease in self._leases.items()
                if lease.status in {"starting", "active"}
            }
            if any(lease.status in {"starting", "active"} for lease in self._leases.values()):
                raise RuntimeError("another database pool fault is already active")
            if normalized_id in self._leases:
                raise RuntimeError("fault_id is already in use")

            lease = _PoolFaultLease(normalized_id, duration_seconds)
            thread = Thread(
                target=self._run,
                args=(lease, pool),
                name=f"database-pool-fault-{normalized_id}",
                daemon=True,
            )
            lease.thread = thread
            self._leases[normalized_id] = lease
            try:
                thread.start()
            except RuntimeError:
                del self._leases[normalized_id]
                raise
        return self._state(lease)

    def _run(self, lease: _PoolFaultLease, pool: SQLiteConnectionPool) -> None:
        failure: str | None = None
        expired = False
        try:
            for _ in range(pool.max_size):
                if lease.cancel.is_set():
                    break
                connection = pool.acquire(timeout=pool.acquire_timeout)
                with self._lock:
                    cancel_after_acquire = lease.cancel.is_set()
                    if not cancel_after_acquire:
                        lease.connections.append(connection)
                if cancel_after_acquire:
                    pool.release(connection)
                    break

            with self._lock:
                if not lease.cancel.is_set() and len(lease.connections) == pool.max_size:
                    lease.status = "active"
                    _logger.info(
                        "database_pool_exhaustion_active",
                        extra={
                            "event_fields": {
                                "fault_id": lease.fault_id,
                                "duration_seconds": lease.duration_seconds,
                            }
                        },
                    )

            if lease.status == "active":
                expired = not lease.cancel.wait(lease.duration_seconds)
        except (DatabasePoolExhausted, sqlite3.Error, RuntimeError) as error:
            failure = str(error)
            _logger.exception(
                "database_pool_exhaustion_failed",
                extra={"event_fields": {"fault_id": lease.fault_id}},
            )
        finally:
            with self._lock:
                connections = list(reversed(lease.connections))
                lease.connections.clear()
            for connection in connections:
                try:
                    pool.release(connection)
                except (sqlite3.Error, RuntimeError) as error:
                    _logger.exception(
                        "database_pool_fault_release_failed",
                        extra={"event_fields": {"fault_id": lease.fault_id}},
                    )
                    failure = failure or str(error)

            with self._lock:
                if failure is not None:
                    lease.status = "failed"
                    lease.error = failure
                elif lease.cancel.is_set():
                    lease.status = "released"
                elif expired:
                    lease.status = "expired"
                else:
                    lease.status = "released"

    def status(self, fault_id: str) -> dict[str, int | float | str] | None:
        with self._lock:
            lease = self._leases.get(fault_id)
            return self._state(lease) if lease is not None else None

    def release(self, fault_id: str) -> dict[str, int | float | str] | None:
        with self._lock:
            lease = self._leases.get(fault_id)
            if lease is None:
                return None
            lease.cancel.set()
            thread = lease.thread
        if thread is not None:
            thread.join(timeout=get_connection_pool().acquire_timeout + 2)
            if thread.is_alive():
                raise RuntimeError("database pool fault did not release before the bounded timeout")
        return self.status(fault_id)

    def release_all(self) -> None:
        with self._lock:
            fault_ids = [
                fault_id
                for fault_id, lease in self._leases.items()
                if lease.status in {"starting", "active"}
            ]
        failures: list[str] = []
        for fault_id in fault_ids:
            try:
                self.release(fault_id)
            except RuntimeError as error:
                failures.append(str(error))
        if failures:
            raise RuntimeError("; ".join(failures))


pool_fault_controller = PoolFaultController()
pool_fault_router = APIRouter(prefix="/_lab/database-pool-faults", tags=["local fault injection"])


def _authorize(request: Request) -> None:
    if not _faults_enabled():
        raise HTTPException(status_code=404, detail="database pool fault controls are disabled")
    client = request.client
    if client is None:
        raise HTTPException(status_code=403, detail="local client required")
    try:
        is_local = ipaddress.ip_address(client.host).is_loopback
    except ValueError:
        is_local = False
    if not is_local:
        raise HTTPException(status_code=403, detail="local client required")


@pool_fault_router.post("", status_code=202)
def start_pool_fault(body: PoolFaultRequest, request: Request) -> dict[str, int | float | str]:
    _authorize(request)
    if not pool_fault_controller._lab_database(get_connection_pool()):
        raise HTTPException(
            status_code=403,
            detail="pool fault control only supports databases inside this lab",
        )
    try:
        return pool_fault_controller.start(body.fault_id, body.duration_seconds)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    except RuntimeError as error:
        raise HTTPException(status_code=409, detail=str(error)) from None


@pool_fault_router.get("/{fault_id}")
def get_pool_fault(fault_id: str, request: Request) -> dict[str, int | float | str]:
    _authorize(request)
    state = pool_fault_controller.status(fault_id)
    if state is None:
        raise HTTPException(status_code=404, detail="pool fault not found")
    return state


@pool_fault_router.delete("/{fault_id}")
def release_pool_fault(fault_id: str, request: Request) -> dict[str, int | float | str]:
    _authorize(request)
    try:
        state = pool_fault_controller.release(fault_id)
    except RuntimeError as error:
        raise HTTPException(status_code=503, detail=str(error)) from None
    if state is None:
        raise HTTPException(status_code=404, detail="pool fault not found")
    return state
