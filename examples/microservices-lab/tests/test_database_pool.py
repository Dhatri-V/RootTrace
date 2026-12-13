from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic
from uuid import uuid4

import pytest
from common import database
from common.database import LAB_ROOT, DatabasePoolExhausted, SQLiteConnectionPool
from common.database_faults import PoolFaultController
from common.schemas import ReservationRequest
from fastapi import HTTPException
from inventory.app import reserve_inventory


@pytest.fixture
def initialized_single_connection_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[SQLiteConnectionPool]:
    database.dispose_connection_pool()
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "microservices_lab.sqlite3")
    monkeypatch.setattr(database, "DATABASE_POOL_SIZE", 2)
    monkeypatch.setattr(database, "DATABASE_POOL_ACQUIRE_TIMEOUT", 0.05)
    try:
        database.initialize_database()
        pool = database.get_connection_pool()
        yield pool
    finally:
        database.dispose_connection_pool()


def test_pool_acquisition_times_out_and_recovers(tmp_path: Path) -> None:
    pool = SQLiteConnectionPool(
        tmp_path / "pool-timeout.sqlite3",
        max_size=1,
        acquire_timeout=0.03,
    )
    connection = pool.acquire()
    try:
        started = monotonic()
        with pytest.raises(DatabasePoolExhausted):
            pool.acquire()
        assert monotonic() - started < 0.5
        assert pool.metrics()["db_pool_checked_out"] == 1
        assert pool.metrics()["pool_timeouts"] == 1

        pool.release(connection)
        recovered = pool.acquire()
        try:
            assert recovered.execute("SELECT 1").fetchone()[0] == 1
        finally:
            pool.release(recovered)
    finally:
        pool.close()


def test_pool_rejects_releasing_the_same_connection_twice(tmp_path: Path) -> None:
    pool = SQLiteConnectionPool(
        tmp_path / "pool-double-release.sqlite3",
        max_size=1,
        acquire_timeout=0.1,
    )
    connection = pool.acquire()
    pool.release(connection)
    try:
        with pytest.raises(RuntimeError, match="not checked out"):
            pool.release(connection)
        recovered = pool.acquire()
        try:
            assert recovered.execute("SELECT 1").fetchone()[0] == 1
        finally:
            pool.release(recovered)
    finally:
        pool.close()


def test_pool_fault_rejects_the_roottrace_database_path() -> None:
    roottrace_database = LAB_ROOT.parents[1] / "data" / "cloudrca.sqlite3"
    pool = SQLiteConnectionPool(
        roottrace_database,
        max_size=1,
        acquire_timeout=0.1,
    )

    assert not PoolFaultController._lab_database(pool)


def test_pool_fault_exhaustion_returns_503_and_recovers(
    initialized_single_connection_pool: SQLiteConnectionPool,
) -> None:
    pool = initialized_single_connection_pool
    controller = PoolFaultController()
    fault_id = str(uuid4())
    try:
        started = controller.start(fault_id, 5)
        assert started["status"] in {"starting", "active"}

        deadline = monotonic() + 2
        status = controller.status(fault_id)
        assert status is not None
        while status["status"] == "starting" and monotonic() < deadline:
            next_status = controller.status(fault_id)
            assert next_status is not None
            status = next_status
        assert status["status"] == "active"
        assert status["pool_size"] == 2
        assert pool.metrics()["db_pool_checked_out"] == 2

        with pytest.raises(HTTPException) as error:
            reserve_inventory("widget-1", ReservationRequest(quantity=1))
        assert error.value.status_code == 503

        released = controller.release(fault_id)
        assert released is not None
        assert released["status"] == "released"
        result = reserve_inventory("widget-1", ReservationRequest(quantity=1))
        assert result.available_quantity == 9
    finally:
        controller.release(fault_id)


def test_pool_connection_can_be_reused_across_threads(tmp_path: Path) -> None:
    pool = SQLiteConnectionPool(
        tmp_path / "pool-thread-reuse.sqlite3",
        max_size=1,
        acquire_timeout=1,
    )
    first = pool.acquire()
    pool.release(first)

    def query() -> int:
        connection = pool.acquire()
        try:
            return int(connection.execute("SELECT 42").fetchone()[0])
        finally:
            pool.release(connection)

    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            assert executor.submit(query).result(timeout=2) == 42
    finally:
        pool.close()
