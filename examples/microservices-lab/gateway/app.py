import os

from common.http_client import UpstreamUnavailable, request_upstream
from common.observability import configure_logging, install_request_logging, request_id_context
from common.schemas import OrderRequest
from fastapi import FastAPI, HTTPException
from fastapi.responses import Response

SERVICE_NAME = os.getenv("SERVICE_NAME", "gateway")
ORDERS_URL = os.getenv("ORDERS_URL", "http://localhost:8001").rstrip("/")
logger = configure_logging(SERVICE_NAME)
app = FastAPI(title="API Gateway")
install_request_logging(app, SERVICE_NAME)


@app.get("/healthz")
def health() -> dict[str, str]:
    return {"status": "ok", "service": SERVICE_NAME}


@app.get("/readyz")
def readiness() -> dict[str, str]:
    try:
        response = request_upstream(f"{ORDERS_URL}/readyz", timeout=2.0)
        if response.status_code != 200:
            raise UpstreamUnavailable("orders health check failed")
    except UpstreamUnavailable:
        logger.exception("orders_service_readiness_failed")
        raise HTTPException(status_code=503, detail="orders service unavailable") from None
    return {"status": "ready", "service": SERVICE_NAME}


@app.post("/orders")
def create_order(order: OrderRequest) -> Response:
    try:
        response = request_upstream(
            f"{ORDERS_URL}/orders",
            method="POST",
            payload=order.model_dump(),
            headers={"X-Request-ID": request_id_context.get()},
            timeout=5.0,
        )
    except UpstreamUnavailable:
        logger.exception("orders_service_unavailable")
        raise HTTPException(status_code=503, detail="orders service unavailable") from None

    logger.info(
        "order_request_forwarded",
        extra={
            "event_fields": {
                "sku": order.sku,
                "quantity": order.quantity,
                "upstream_status": response.status_code,
            }
        },
    )
    return Response(
        content=response.content,
        status_code=response.status_code,
        media_type=response.content_type,
    )
