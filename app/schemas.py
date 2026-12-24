from decimal import Decimal
import uuid
from pydantic import BaseModel, Field
from app.models import OrderStatus, PaymentStatus


class Coord(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class CreateOrderRequest(BaseModel):
    restaurant_id: uuid.UUID
    total: Decimal = Field(..., gt=0)
    pickup: Coord
    dropoff: Coord


class OrderResponse(BaseModel):
    id: uuid.UUID
    customer_id: uuid.UUID
    restaurant_id: uuid.UUID
    assigned_rider_id: uuid.UUID | None = None
    status: OrderStatus
    payment_status: PaymentStatus
    total: Decimal
    delay_reason: str | None = None

    model_config = {"from_attributes": True}


class UpdateOrderStatusRequest(BaseModel):
    status: OrderStatus
    delay_reason: str | None = None


class PaymentWebhookData(BaseModel):
    order_id: uuid.UUID
    amount: Decimal


class PaymentWebhookPayload(BaseModel):
    id: str = Field(..., min_length=1)
    type: str
    data: PaymentWebhookData