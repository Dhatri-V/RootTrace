import os
import sqlite3

from common.database import database_connection, database_lifespan
from common.database_faults import pool_fault_router
from common.observability import configure_logging, install_request_logging
from common.schemas import InventoryResponse, ReservationRequest
from fastapi import FastAPI, HTTPException, Query

SERVICE_NAME = os.getenv("SERVICE_NAME", "inventory")
logger = configure_logging(SERVICE_NAME)
app = FastAPI(title="Inventory Service", lifespan=database_lifespan)
install_request_logging(app, SERVICE_NAME)
app.include_router(pool_fault_router)


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok", "service": SERVICE_NAME}


@app.get("/readyz")
def readiness() -> dict[str, str]:
    try:
        with database_connection() as connection:
            connection.execute("SELECT 1")
    except sqlite3.Error:
        logger.exception("database_readiness_failed")
        raise HTTPException(status_code=503, detail="database unavailable") from None
    return {"status": "ready", "service": SERVICE_NAME}


@app.get("/inventory/{sku}", response_model=InventoryResponse)
def check_inventory(sku: str, quantity: int = Query(gt=0, le=100)) -> InventoryResponse:
    try:
        with database_connection() as connection:
            product = connection.execute(
                "SELECT stock FROM products WHERE sku = ?",
                (sku,),
            ).fetchone()
    except sqlite3.Error:
        logger.exception(
            "inventory_database_query_failed",
            extra={"event_fields": {"sku": sku}},
        )
        raise HTTPException(status_code=503, detail="inventory database unavailable") from None

    if product is None:
        logger.warning(
            "inventory_product_not_found",
            extra={"event_fields": {"sku": sku}},
        )
        raise HTTPException(status_code=404, detail="product not found")

    available_quantity = int(product[0])
    available = available_quantity >= quantity
    logger.info(
        "inventory_checked",
        extra={
            "event_fields": {
                "sku": sku,
                "requested_quantity": quantity,
                "available_quantity": available_quantity,
                "available": available,
            }
        },
    )
    return InventoryResponse(
        sku=sku,
        available=available,
        available_quantity=available_quantity,
    )


@app.post("/inventory/{sku}/reserve", response_model=InventoryResponse)
def reserve_inventory(sku: str, reservation: ReservationRequest) -> InventoryResponse:
    quantity = reservation.quantity
    try:
        with database_connection() as connection:
            result = connection.execute(
                "UPDATE products SET stock = stock - ? WHERE sku = ? AND stock >= ?",
                (quantity, sku, quantity),
            )
            reserved = result.rowcount == 1
            product = connection.execute(
                "SELECT stock FROM products WHERE sku = ?",
                (sku,),
            ).fetchone()
    except sqlite3.Error:
        logger.exception(
            "inventory_reservation_failed",
            extra={"event_fields": {"sku": sku, "requested_quantity": quantity}},
        )
        raise HTTPException(status_code=503, detail="inventory database unavailable") from None

    if product is None:
        logger.warning(
            "inventory_reservation_unknown_product",
            extra={"event_fields": {"sku": sku, "requested_quantity": quantity}},
        )
        raise HTTPException(status_code=404, detail="product not found")

    available_quantity = int(product[0])
    if not reserved:
        logger.error(
            "inventory_reservation_rejected",
            extra={
                "event_fields": {
                    "sku": sku,
                    "requested_quantity": quantity,
                    "available_quantity": available_quantity,
                }
            },
        )
        raise HTTPException(status_code=409, detail="insufficient stock")

    logger.info(
        "inventory_reserved",
        extra={
            "event_fields": {
                "sku": sku,
                "requested_quantity": quantity,
                "remaining_quantity": available_quantity,
            }
        },
    )
    return InventoryResponse(
        sku=sku,
        available=True,
        available_quantity=available_quantity,
    )


@app.post("/inventory/{sku}/release")
def release_inventory(sku: str, reservation: ReservationRequest) -> dict[str, int | str]:
    quantity = reservation.quantity
    try:
        with database_connection() as connection:
            result = connection.execute(
                "UPDATE products SET stock = stock + ? WHERE sku = ?",
                (quantity, sku),
            )
            product = (
                connection.execute(
                    "SELECT stock FROM products WHERE sku = ?",
                    (sku,),
                ).fetchone()
                if result.rowcount == 1
                else None
            )
    except sqlite3.Error:
        logger.exception(
            "inventory_release_failed",
            extra={"event_fields": {"sku": sku, "released_quantity": quantity}},
        )
        raise HTTPException(status_code=503, detail="inventory database unavailable") from None

    if product is None:
        logger.warning(
            "inventory_release_unknown_product",
            extra={"event_fields": {"sku": sku, "released_quantity": quantity}},
        )
        raise HTTPException(status_code=404, detail="product not found")

    available_quantity = int(product[0])
    logger.info(
        "inventory_released",
        extra={
            "event_fields": {
                "sku": sku,
                "released_quantity": quantity,
                "available_quantity": available_quantity,
            }
        },
    )
    return {
        "sku": sku,
        "released_quantity": quantity,
        "available_quantity": available_quantity,
    }
