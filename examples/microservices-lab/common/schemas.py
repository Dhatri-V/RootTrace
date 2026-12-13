from pydantic import BaseModel, Field


class OrderRequest(BaseModel):
    sku: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    quantity: int = Field(gt=0, le=100)


class OrderResponse(BaseModel):
    order_id: str
    sku: str
    quantity: int
    created_at: str


class InventoryResponse(BaseModel):
    sku: str
    available: bool
    available_quantity: int


class ReservationRequest(BaseModel):
    quantity: int = Field(gt=0, le=100)
