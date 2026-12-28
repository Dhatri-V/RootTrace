from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest
from common import database
from common.database import DatabasePoolExhausted, SQLiteConnectionPool
from common.database_faults import PoolFaultController
from common.schemas import ReservationRequest
from fastapi import HTTPException
from inventory.app import reserve_inventory


def _temporary_database_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
) -> Path:
    lab_root = tmp_path / "microservices-lab"
    data_root = lab_root / "data"
    data_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(database, "LAB_ROOT", lab_root)
    monkeypatch.setattr(database, "LAB_DATA_ROOT", data_root)
    return data_root / filename


@pytest.fixture
def initialized_single_connection_pool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[SQLiteConnectionPool]:
    database.dispose_connection_pool()
    database_path = _temporary_database_path(
        tmp_path,
        monkeypatch,
        "microservices_lab.sqlite3",
    )
    monkeypatch.setattr(database, "DATABASE_PATH", database_path)
    monkeypatch.setattr(database, "DATABASE_POOL_SIZE", 2)
    monkeypatch.setattr(database, "DATABASE_POOL_ACQUIRE_TIMEOUT", 0.05)
    try:
        database.initialize_database()
        pool = database.get_connection_pool()
        yield pool
    finally:
        database.dispose_connection_pool()


def test_default_database_path_is_inside_dedicated_data_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_path = _temporary_database_path(
        tmp_path,
        monkeypatch,
        "microservices_lab.sqlite3",
    )
    monkeypatch.setattr(database, "DATABASE_PATH", database_path)

    assert database._resolve_database_path() == database_path.resolve()


def test_custom_database_path_is_normalized_inside_dedicated_data_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected_path = _temporary_database_path(tmp_path, monkeypatch, "custom.sqlite3")
    configured_path = expected_path.parent / "nested" / ".." / expected_path.name
    monkeypatch.setattr(database, "DATABASE_PATH", configured_path)

    assert database._resolve_database_path() == expected_path.resolve()


def test_database_initialization_rejects_relative_traversal_without_creating_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _temporary_database_path(tmp_path, monkeypatch, "unused.sqlite3")
    outside_path = tmp_path / "outside.sqlite3"
    configured_path = database.LAB_DATA_ROOT / ".." / ".." / outside_path.name
    monkeypatch.setattr(database, "DATABASE_PATH", configured_path)

    with pytest.raises(ValueError, match="dedicated lab data directory"):
        database.initialize_database()

    assert not outside_path.exists()


def test_database_path_rejects_roottrace_database_without_opening_it() -> None:
    roottrace_database = database.LAB_ROOT.parents[1] / "data" / "cloudrca.sqlite3"

    with pytest.raises(ValueError, match="dedicated lab data directory"):
        database._resolve_database_path(roottrace_database)


def test_database_path_rejects_data_directory_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lab_root = tmp_path / "microservices-lab"
    lab_root.mkdir()
    outside_data = tmp_path / "outside-data"
    outside_data.mkdir()
    data_link = lab_root / "data"
    try:
        data_link.symlink_to(outside_data, target_is_directory=True)
    except (NotImplementedError, OSError) as error:
        pytest.skip(f"directory symlinks are unavailable: {error}")

    monkeypatch.setattr(database, "LAB_ROOT", lab_root)
    monkeypatch.setattr(database, "LAB_DATA_ROOT", data_link)
    monkeypatch.setattr(database, "DATABASE_PATH", data_link / "microservices_lab.sqlite3")

    with pytest.raises(ValueError, match="must not be a symlink"):
        database.initialize_database()

    assert not (outside_data / "microservices_lab.sqlite3").exists()


def test_pool_acquisition_times_out_and_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = SQLiteConnectionPool(
        _temporary_database_path(tmp_path, monkeypatch, "pool-timeout.sqlite3"),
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


def test_pool_rejects_releasing_the_same_connection_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = SQLiteConnectionPool(
        _temporary_database_path(tmp_path, monkeypatch, "pool-double-release.sqlite3"),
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
            sleep(0.01)  # polling without a pause can keep the fault's thread from getting the lock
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


def test_pool_connection_can_be_reused_across_threads(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = SQLiteConnectionPool(
        _temporary_database_path(tmp_path, monkeypatch, "pool-thread-reuse.sqlite3"),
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
