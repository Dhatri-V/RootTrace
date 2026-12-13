from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from common import database
from common.schemas import ReservationRequest
from fastapi import HTTPException
from inventory.app import release_inventory, reserve_inventory


@pytest.fixture
def initialized_database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    lab_root = tmp_path / "microservices-lab"
    data_root = lab_root / "data"
    path = data_root / "microservices_lab.sqlite3"
    monkeypatch.setattr(database, "LAB_ROOT", lab_root)
    monkeypatch.setattr(database, "LAB_DATA_ROOT", data_root)
    monkeypatch.setattr(database, "DATABASE_PATH", path)
    try:
        database.initialize_database()
        yield path
    finally:
        database.dispose_connection_pool()


def _stock() -> int | None:
    with database.database_connection() as connection:
        product = connection.execute(
            "SELECT stock FROM products WHERE sku = ?",
            ("widget-1",),
        ).fetchone()
    return int(product[0]) if product is not None else None


def test_successful_reservation_decrements_stock(initialized_database: Path) -> None:
    result = reserve_inventory("widget-1", ReservationRequest(quantity=4))

    assert result.available is True
    assert result.available_quantity == 6
    assert _stock() == 6


def test_successful_release_restores_stock(initialized_database: Path) -> None:
    reserve_inventory("widget-1", ReservationRequest(quantity=4))

    result = release_inventory("widget-1", ReservationRequest(quantity=4))

    assert result["available_quantity"] == 10
    assert _stock() == 10


def test_insufficient_stock_does_not_change_stock(initialized_database: Path) -> None:
    with pytest.raises(HTTPException) as error:
        reserve_inventory("widget-1", ReservationRequest(quantity=11))

    assert error.value.status_code == 409
    assert _stock() == 10


def test_unknown_product_returns_not_found(initialized_database: Path) -> None:
    with pytest.raises(HTTPException) as error:
        reserve_inventory("missing-sku", ReservationRequest(quantity=1))

    assert error.value.status_code == 404
    assert _stock() == 10


def test_release_unknown_product_returns_not_found(initialized_database: Path) -> None:
    with pytest.raises(HTTPException) as error:
        release_inventory("missing-sku", ReservationRequest(quantity=1))

    assert error.value.status_code == 404
    assert _stock() == 10


def test_concurrent_reservations_cannot_oversell(initialized_database: Path) -> None:
    request_count = 12
    start = Barrier(request_count)

    def reserve_one(_: int) -> int:
        start.wait()
        try:
            reserve_inventory("widget-1", ReservationRequest(quantity=1))
        except HTTPException as error:
            return error.status_code
        return 200

    with ThreadPoolExecutor(max_workers=request_count) as executor:
        outcomes = list(executor.map(reserve_one, range(request_count)))

    assert outcomes.count(200) == 10
    assert outcomes.count(409) == 2
    assert _stock() == 0
