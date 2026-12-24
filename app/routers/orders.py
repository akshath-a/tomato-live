from datetime import datetime, timezone
import json
import uuid
from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AuthPrincipal, get_current_user, require_roles
from app.database import get_db
from app.errors import AppError
from app.models import Order, OrderStatus, Rider, Role
from app.redis_client import redis_client
from app.schemas import CreateOrderRequest, OrderResponse, UpdateOrderStatusRequest
from app.services.state_machine import validate_transition

router = APIRouter(prefix="/api/orders", tags=["orders"])
DISPATCH_QUEUE_KEY = "dispatch:queue"


@router.post("", response_model=OrderResponse, status_code=201)
async def create_order(
    body: CreateOrderRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    principal: AuthPrincipal = Depends(require_roles(Role.CUSTOMER, Role.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    if not idempotency_key:
        raise AppError(422, "MISSING_IDEMPOTENCY_KEY", "Idempotency-Key header is required")

    existing_q = await db.execute(
        select(Order).where(Order.customer_id == principal.user_id, Order.idempotency_key == idempotency_key)
    )
    existing = existing_q.scalar_one_or_none()
    if existing:
        return existing

    order = Order(
        customer_id=principal.user_id,
        restaurant_id=body.restaurant_id,
        total=body.total,
        idempotency_key=idempotency_key,
        pickup_lat=body.pickup.lat,
        pickup_lng=body.pickup.lng,
        drop_lat=body.dropoff.lat,
        drop_lng=body.dropoff.lng,
    )
    db.add(order)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        replay = (
            await db.execute(
                select(Order).where(Order.customer_id == principal.user_id, Order.idempotency_key == idempotency_key)
            )
        ).scalar_one()
        return replay

    await db.refresh(order)
    return order


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: uuid.UUID,
    principal: AuthPrincipal = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = (await db.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    if principal.role == Role.CUSTOMER and order.customer_id != principal.user_id:
        raise AppError(403, "FORBIDDEN", "Cannot view another customer's order")
    if principal.role == Role.RIDER and order.assigned_rider_id != principal.profile_id:
        raise AppError(403, "FORBIDDEN", "Order is not assigned to this rider")

    return order


@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status(
    order_id: uuid.UUID,
    body: UpdateOrderStatusRequest,
    principal: AuthPrincipal = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = (await db.execute(select(Order).where(Order.id == order_id).with_for_update())).scalar_one_or_none()
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")

    validate_transition(order, body.status, principal.role, principal.profile_id)

    order.status = body.status
    if body.delay_reason:
        order.delay_reason = body.delay_reason
    if body.status == OrderStatus.READY:
        order.ready_at = datetime.now(timezone.utc)
    if body.status == OrderStatus.DELIVERED and order.assigned_rider_id:
        rider = (
            await db.execute(select(Rider).where(Rider.id == order.assigned_rider_id).with_for_update())
        ).scalar_one_or_none()
        if rider and rider.active_orders_count > 0:
            rider.active_orders_count -= 1

    await db.commit()
    await db.refresh(order)

    # Async dispatch handoff: never dispatch synchronously inside HTTP request
    if order.status == OrderStatus.READY and order.assigned_rider_id is None:
        await redis_client.rpush(DISPATCH_QUEUE_KEY, str(order.id))

    await redis_client.publish(
        f"order:track:{order.id}",
        json.dumps({"type": "status", "order_id": str(order.id), "status": order.status.value}),
    )
    return order


@router.get("/{order_id}/track")
async def track_order_sse(
    order_id: uuid.UUID,
    request: Request,
    principal: AuthPrincipal = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = (await db.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
    if not order:
        raise AppError(404, "ORDER_NOT_FOUND", "Order not found")
    if principal.role == Role.CUSTOMER and order.customer_id != principal.user_id:
        raise AppError(403, "FORBIDDEN", "Cannot track another customer's order")

    async def event_stream():
        snapshot = {
            "type": "snapshot",
            "order_id": str(order.id),
            "status": order.status.value,
            "assigned_rider_id": str(order.assigned_rider_id) if order.assigned_rider_id else None,
        }
        yield f"data: {json.dumps(snapshot)}\n\n"

        pubsub = redis_client.pubsub()
        channel = f"order:track:{order.id}"
        await pubsub.subscribe(channel)
        try:
            async for message in pubsub.listen():
                if await request.is_disconnected():
                    break
                if message["type"] == "message":
                    yield f"data: {message['data']}\n\n"
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()

    return StreamingResponse(event_stream(), media_type="text/event-stream")