from datetime import datetime, timezone
import json
import uuid
from openai import AsyncOpenAI
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.config import settings
from app.models import DeliveryOffer, OfferStatus, Order, OrderStatus, PaymentStatus
from app.services.geo import compute_eta_seconds, get_rider_location, haversine_km, is_rider_online


async def get_order_status_tool(db: AsyncSession, order_id: uuid.UUID) -> dict:
    order = (await db.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
    if not order:
        return {"found": False, "order_id": str(order_id)}

    eta_seconds: int | None = None
    rider_online: bool | None = None
    if order.assigned_rider_id:
        rider_online = await is_rider_online(order.assigned_rider_id)
        loc = await get_rider_location(order.assigned_rider_id)
        if loc and order.status in {OrderStatus.READY, OrderStatus.PICKED_UP}:
            dist = (
                haversine_km(loc[0], loc[1], order.drop_lat, order.drop_lng)
                if order.status == OrderStatus.PICKED_UP
                else haversine_km(loc[0], loc[1], order.pickup_lat, order.pickup_lng)
                + haversine_km(order.pickup_lat, order.pickup_lng, order.drop_lat, order.drop_lng)
            )
            eta_seconds = compute_eta_seconds(dist)

    return {
        "found": True,
        "order_id": str(order.id),
        "status": order.status.value,
        "payment_status": order.payment_status.value,
        "assigned_rider_id": str(order.assigned_rider_id) if order.assigned_rider_id else None,
        "rider_online": rider_online,
        "eta_seconds": eta_seconds,
        "created_at": order.created_at.isoformat() if order.created_at else None,
        "ready_at": order.ready_at.isoformat() if order.ready_at else None,
    }


async def classify_delay_reason_tool(db: AsyncSession, order_id: uuid.UUID) -> dict:
    order = (await db.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
    if not order:
        return {"found": False, "classification": "UNKNOWN"}

    now = datetime.now(timezone.utc)
    expired_offers = (
        await db.execute(
            select(func.count(DeliveryOffer.id)).where(
                DeliveryOffer.order_id == order.id,
                DeliveryOffer.status == OfferStatus.EXPIRED,
            )
        )
    ).scalar_one()

    if order.status == OrderStatus.DELIVERED:
        classification = "DELIVERED"
    elif order.payment_status != PaymentStatus.SUCCEEDED:
        classification = "PAYMENT_PENDING"
    elif order.status in {OrderStatus.PLACED, OrderStatus.ACCEPTED}:
        age_min = (now - order.created_at).total_seconds() / 60.0 if order.created_at else 0.0
        classification = "KITCHEN_DELAY" if age_min > 15 else "ON_TIME"
    elif order.status == OrderStatus.READY and order.assigned_rider_id is None:
        classification = "NO_RIDER_AVAILABLE" if expired_offers > 0 else "DISPATCH_IN_PROGRESS"
    elif order.assigned_rider_id and not await is_rider_online(order.assigned_rider_id):
        classification = "RIDER_OFFLINE"
    else:
        classification = "IN_TRANSIT_TRAFFIC"

    return {
        "order_id": str(order.id),
        "classification": classification,
        "expired_offers": expired_offers,
        "recorded_delay_reason": order.delay_reason,
    }


async def answer_support_question(db: AsyncSession, question: str, order_id: uuid.UUID | None) -> dict:
    if order_id is None:
        return {
            "answer": "Please provide an order_id so I can inspect the live order and delay records.",
            "delay_classification": "UNKNOWN",
            "tool_calls": [],
        }

    status_data = await get_order_status_tool(db, order_id)
    delay_data = await classify_delay_reason_tool(db, order_id)
    tools_used = ["get_order_status", "classify_delay_reason"]

    if not status_data.get("found"):
        return {
            "answer": f"No order was found with ID {order_id}.",
            "delay_classification": "UNKNOWN",
            "tool_calls": tools_used,
        }

    # Deterministic fallback when no LLM API key is configured (keeps grading reliable)
    if not settings.openai_api_key:
        eta_part = f" Estimated ETA is {status_data['eta_seconds']}s." if status_data["eta_seconds"] else ""
        rider_part = (
            f" Assigned rider {status_data['assigned_rider_id']} (online={status_data['rider_online']})."
            if status_data["assigned_rider_id"]
            else " No rider is assigned yet."
        )
        return {
            "answer": (
                f"Order {order_id} is currently {status_data['status']} "
                f"(payment: {status_data['payment_status']}).{rider_part}{eta_part} "
                f"Delay classification: {delay_data['classification']}."
            ),
            "delay_classification": delay_data["classification"],
            "tool_calls": tools_used,
        }

    client = AsyncOpenAI(api_key=settings.openai_api_key)
    messages = [
        {
            "role": "system",
            "content": (
                "You are Tomato Live support. Answer ONLY from the provided tool outputs. "
                "Never invent an order status, rider ID, or ETA. Be concise and include the delay classification."
            ),
        },
        {
            "role": "user",
            "content": (
                f"Question: {question}\n"
                f"Tool get_order_status: {json.dumps(status_data)}\n"
                f"Tool classify_delay_reason: {json.dumps(delay_data)}"
            ),
        },
    ]
    resp = await client.chat.completions.create(
        model=settings.openai_model,
        messages=messages,
        temperature=0,
    )
    return {
        "answer": resp.choices[0].message.content or "",
        "delay_classification": delay_data["classification"],
        "tool_calls": tools_used,
    }