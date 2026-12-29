import json
import os
import sqlite3
from uuid import uuid4

from common.database import database_connection, database_lifespan
from common.database_faults import pool_fault_router
from common.http_client import UpstreamUnavailable, request_upstream
from common.observability import configure_logging, install_request_logging, request_id_context
from common.schemas import InventoryResponse, OrderRequest, OrderResponse
from fastapi import FastAPI, HTTPException

SERVICE_NAME = os.getenv("SERVICE_NAME", "orders")
INVENTORY_URL = os.getenv("INVENTORY_URL", "http://localhost:8002").rstrip("/")
CURRENCY = "INR"
logger = configure_logging(SERVICE_NAME)
app = FastAPI(title="Orders Service", lifespan=database_lifespan)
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
        response = request_upstream(f"{INVENTORY_URL}/readyz", timeout=2.0)
        if response.status_code != 200:
            raise UpstreamUnavailable("inventory health check failed")
    except (sqlite3.Error, UpstreamUnavailable):
        logger.exception("orders_dependency_readiness_failed")
        raise HTTPException(status_code=503, detail="orders dependencies unavailable") from None
    return {"status": "ready", "service": SERVICE_NAME}


@app.post("/orders", response_model=OrderResponse, status_code=201)
def create_order(order: OrderRequest) -> OrderResponse:
    try:
        response = request_upstream(
            f"{INVENTORY_URL}/inventory/{order.sku}/reserve",
            method="POST",
            payload={"quantity": order.quantity},
            headers={"X-Request-ID": request_id_context.get()},
            timeout=3.0,
        )
    except UpstreamUnavailable:
        logger.exception(
            "inventory_service_unavailable",
            extra={"event_fields": {"sku": order.sku}},
        )
        logger.error(
            "inventory_reservation_outcome_unknown",
            extra={
                "event_fields": {
                    "sku": order.sku,
                    "requested_quantity": order.quantity,
                    "reason": "inventory request failed before a response was received",
                }
            },
        )
        raise HTTPException(status_code=503, detail="inventory service unavailable") from None

    if response.status_code == 404:
        logger.warning(
            "order_rejected_unknown_product",
            extra={"event_fields": {"sku": order.sku}},
        )
        raise HTTPException(status_code=404, detail="product not found")
    if response.status_code == 409:
        logger.error(
            "order_rejected_insufficient_stock",
            extra={
                "event_fields": {
                    "sku": order.sku,
                    "requested_quantity": order.quantity,
                }
            },
        )
        raise HTTPException(status_code=409, detail="insufficient stock")
    if response.status_code != 200:
        logger.error(
            "inventory_service_error",
            extra={
                "event_fields": {
                    "sku": order.sku,
                    "upstream_status": response.status_code,
                }
            },
        )
        logger.error(
            "inventory_reservation_outcome_unknown",
            extra={
                "event_fields": {
                    "sku": order.sku,
                    "requested_quantity": order.quantity,
                    "upstream_status": response.status_code,
                }
            },
        )
        raise HTTPException(status_code=503, detail="inventory service error")

    try:
        inventory = InventoryResponse.model_validate(json.loads(response.content))
    except (ValueError, TypeError):
        logger.exception(
            "inventory_reservation_outcome_unknown",
            extra={
                "event_fields": {
                    "sku": order.sku,
                    "requested_quantity": order.quantity,
                    "reason": "inventory response was invalid",
                }
            },
        )
        raise HTTPException(status_code=502, detail="invalid inventory response") from None

    if not inventory.available or inventory.sku != order.sku:
        logger.error(
            "inventory_reservation_response_inconsistent",
            extra={
                "event_fields": {
                    "sku": order.sku,
                    "inventory_sku": inventory.sku,
                    "requested_quantity": order.quantity,
                    "available": inventory.available,
                    "available_quantity": inventory.available_quantity,
                    "reservation_outcome": "unknown",
                }
            },
        )
        raise HTTPException(
            status_code=502,
            detail="inconsistent inventory reservation response",
        )

    order_id = str(uuid4())
    try:
        with database_connection() as connection:
            connection.execute(
                """
                INSERT INTO orders (order_id, sku, quantity, currency)
                VALUES (?, ?, ?, ?)
                """,
                (order_id, order.sku, order.quantity, CURRENCY),
            )
            created_at = connection.execute(
                "SELECT created_at FROM orders WHERE order_id = ?",
                (order_id,),
            ).fetchone()[0]
    except sqlite3.Error:
        logger.exception(
            "order_persistence_failed",
            extra={"event_fields": {"sku": order.sku, "order_id": order_id}},
        )
        try:
            release = request_upstream(
                f"{INVENTORY_URL}/inventory/{order.sku}/release",
                method="POST",
                payload={"quantity": order.quantity},
                headers={"X-Request-ID": request_id_context.get()},
                timeout=3.0,
            )
        except UpstreamUnavailable:
            logger.exception(
                "inventory_release_unavailable",
                extra={
                    "event_fields": {
                        "sku": order.sku,
                        "order_id": order_id,
                        "quantity": order.quantity,
                        "compensation_outcome": "unknown",
                    }
                },
            )
        else:
            if release.status_code != 200:
                logger.error(
                    "inventory_release_rejected",
                    extra={
                        "event_fields": {
                            "sku": order.sku,
                            "order_id": order_id,
                            "quantity": order.quantity,
                            "upstream_status": release.status_code,
                            "compensation_outcome": "unknown",
                        }
                    },
                )
        raise HTTPException(status_code=503, detail="could not save order") from None

    logger.info(
        "order_created",
        extra={
            "event_fields": {
                "order_id": order_id,
                "sku": order.sku,
                "quantity": order.quantity,
            }
        },
    )
    return OrderResponse(
        order_id=order_id,
        sku=order.sku,
        quantity=order.quantity,
        created_at=created_at,
    )
