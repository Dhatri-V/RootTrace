import json
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from common import database
from common.http_client import UpstreamResponse, UpstreamUnavailable
from common.observability import request_id_context
from common.schemas import OrderRequest, ReservationRequest
from fastapi import HTTPException
from inventory.app import release_inventory, reserve_inventory
from orders import app as orders


@pytest.fixture
def initialized_order_database(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Path]:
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


def _order_count() -> int:
    with database.database_connection() as connection:
        return int(connection.execute("SELECT COUNT(*) FROM orders").fetchone()[0])


def _stock() -> int:
    with database.database_connection() as connection:
        return int(
            connection.execute(
                "SELECT stock FROM products WHERE sku = ?",
                ("widget-1",),
            ).fetchone()[0]
        )


def _inventory_response(status_code: int) -> UpstreamResponse:
    body = json.dumps(
        {"sku": "widget-1", "available": True, "available_quantity": 7}
    ).encode("utf-8")
    return UpstreamResponse(status_code, body, "application/json")


def test_order_is_created_after_successful_reservation(
    initialized_order_database: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: dict[str, Any] = {}

    def reserve(url: str, **kwargs: Any) -> UpstreamResponse:
        calls["url"] = url
        calls.update(kwargs)
        return _inventory_response(200)

    monkeypatch.setattr(orders, "request_upstream", reserve)
    token = request_id_context.set("order-reservation-test")
    try:
        result = orders.create_order(OrderRequest(sku="widget-1", quantity=3))
    finally:
        request_id_context.reset(token)

    assert result.sku == "widget-1"
    assert result.quantity == 3
    assert calls["url"].endswith("/inventory/widget-1/reserve")
    assert calls["method"] == "POST"
    assert calls["payload"] == {"quantity": 3}
    assert calls["headers"] == {"X-Request-ID": "order-reservation-test"}
    assert _order_count() == 1


@pytest.mark.parametrize(
    ("status_code", "detail"),
    [(409, "insufficient stock"), (404, "product not found")],
)
def test_reservation_rejections_do_not_create_order(
    initialized_order_database: Path,
    monkeypatch: pytest.MonkeyPatch,
    status_code: int,
    detail: str,
) -> None:
    monkeypatch.setattr(
        orders,
        "request_upstream",
        lambda *args, **kwargs: UpstreamResponse(status_code, b"{}", "application/json"),
    )

    with pytest.raises(HTTPException) as error:
        orders.create_order(OrderRequest(sku="widget-1", quantity=3))

    assert error.value.status_code == status_code
    assert error.value.detail == detail
    assert _order_count() == 0


@pytest.mark.parametrize(
    "inventory_body",
    [
        {"sku": "widget-1", "available": False, "available_quantity": 7},
        {"sku": "other-widget", "available": True, "available_quantity": 7},
    ],
)
def test_inconsistent_reservation_response_is_rejected_without_release(
    initialized_order_database: Path,
    monkeypatch: pytest.MonkeyPatch,
    inventory_body: dict[str, object],
) -> None:
    calls: list[str] = []

    def inventory_request(url: str, **kwargs: Any) -> UpstreamResponse:
        calls.append(url)
        return UpstreamResponse(200, json.dumps(inventory_body).encode("utf-8"), "application/json")

    monkeypatch.setattr(orders, "request_upstream", inventory_request)

    with pytest.raises(HTTPException) as error:
        orders.create_order(OrderRequest(sku="widget-1", quantity=3))

    assert error.value.status_code == 502
    assert error.value.detail == "inconsistent inventory reservation response"
    assert _order_count() == 0
    assert len(calls) == 1
    assert calls[0].endswith("/inventory/widget-1/reserve")


def test_malformed_reservation_response_is_not_blindly_released(
    initialized_order_database: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []

    def inventory_request(url: str, **kwargs: Any) -> UpstreamResponse:
        calls.append(url)
        if url.endswith("/reserve"):
            reservation = ReservationRequest.model_validate(kwargs["payload"])
            reserve_inventory("widget-1", reservation)
            return UpstreamResponse(200, b"not-json", "application/json")
        raise AssertionError("an unconfirmed reservation must not be released")

    monkeypatch.setattr(orders, "request_upstream", inventory_request)
    with caplog.at_level(logging.ERROR):
        with pytest.raises(HTTPException) as error:
            orders.create_order(OrderRequest(sku="widget-1", quantity=3))

    assert error.value.status_code == 502
    assert error.value.detail == "invalid inventory response"
    assert _stock() == 7
    assert _order_count() == 0
    assert len(calls) == 1
    assert "inventory_reservation_outcome_unknown" in [
        record.getMessage() for record in caplog.records
    ]


def test_unexpected_inventory_http_error_does_not_create_order(
    initialized_order_database: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(
        orders,
        "request_upstream",
        lambda *args, **kwargs: UpstreamResponse(500, b"{}", "application/json"),
    )

    with caplog.at_level(logging.ERROR):
        with pytest.raises(HTTPException) as error:
            orders.create_order(OrderRequest(sku="widget-1", quantity=3))

    assert error.value.status_code == 503
    assert error.value.detail == "inventory service error"
    assert _order_count() == 0
    assert "inventory_reservation_outcome_unknown" in [
        record.getMessage() for record in caplog.records
    ]


def test_unavailable_inventory_returns_503_without_creating_order(
    initialized_order_database: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable(*args: Any, **kwargs: Any) -> UpstreamResponse:
        raise UpstreamUnavailable("inventory service unavailable")

    monkeypatch.setattr(orders, "request_upstream", unavailable)

    with pytest.raises(HTTPException) as error:
        orders.create_order(OrderRequest(sku="widget-1", quantity=3))

    assert error.value.status_code == 503
    assert error.value.detail == "inventory service unavailable"
    assert _order_count() == 0


def test_failed_order_persistence_releases_reserved_stock(
    initialized_order_database: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def inventory_request(url: str, **kwargs: Any) -> UpstreamResponse:
        calls.append((url, kwargs))
        reservation = ReservationRequest.model_validate(kwargs["payload"])
        if url.endswith("/reserve"):
            reserved = reserve_inventory("widget-1", reservation)
            content = reserved.model_dump_json().encode("utf-8")
        else:
            released = release_inventory("widget-1", reservation)
            content = json.dumps(released).encode("utf-8")
        return UpstreamResponse(200, content, "application/json")

    failed_connection = MagicMock()
    failed_connection.__enter__.side_effect = sqlite3.OperationalError("simulated write failure")
    monkeypatch.setattr(orders, "request_upstream", inventory_request)
    monkeypatch.setattr(orders, "database_connection", lambda: failed_connection)
    token = request_id_context.set("order-compensation-test")
    try:
        with pytest.raises(HTTPException) as error:
            orders.create_order(OrderRequest(sku="widget-1", quantity=3))
    finally:
        request_id_context.reset(token)

    assert error.value.status_code == 503
    assert error.value.detail == "could not save order"
    assert _stock() == 10
    assert _order_count() == 0
    assert calls[0][0].endswith("/reserve")
    assert calls[1][0].endswith("/release")
    assert calls[1][1]["headers"] == {"X-Request-ID": "order-compensation-test"}


def test_compensation_failure_is_logged_without_hiding_persistence_error(
    initialized_order_database: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def inventory_request(url: str, **kwargs: Any) -> UpstreamResponse:
        if url.endswith("/reserve"):
            reservation = ReservationRequest.model_validate(kwargs["payload"])
            result = reserve_inventory("widget-1", reservation)
            return UpstreamResponse(200, result.model_dump_json().encode("utf-8"), "application/json")
        raise UpstreamUnavailable("inventory release unavailable")

    failed_connection = MagicMock()
    failed_connection.__enter__.side_effect = sqlite3.OperationalError("simulated write failure")
    monkeypatch.setattr(orders, "request_upstream", inventory_request)
    monkeypatch.setattr(orders, "database_connection", lambda: failed_connection)

    with caplog.at_level(logging.ERROR):
        with pytest.raises(HTTPException) as error:
            orders.create_order(OrderRequest(sku="widget-1", quantity=3))

    assert error.value.status_code == 503
    assert error.value.detail == "could not save order"
    assert _stock() == 7
    assert "order_persistence_failed" in [record.getMessage() for record in caplog.records]
    assert "inventory_release_unavailable" in [record.getMessage() for record in caplog.records]
