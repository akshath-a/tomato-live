from datetime import datetime, timezone
import json
import uuid
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AuthPrincipal, require_roles
from app.database import get_db
from app.errors import AppError
from app.models import DeliveryOffer, OfferStatus, Order, OrderStatus, Rider, Role
from app.redis_client import redis_client
from app.services.geo import compute_eta_seconds, get_rider_location, haversine_km, upsert_rider_location

router = APIRouter(prefix="/api/riders", tags=["riders"])


class LocationPingRequest(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


def _assert_rider_access(principal: AuthPrincipal, rider_id: uuid.UUID) -> None:
    if principal.role == Role.ADMIN:
        return
    if principal.role != Role.RIDER or principal.profile_id != rider_id:
        raise AppError(403, "FORBIDDEN", "Cannot access another rider's endpoints")


@router.post("/{rider_id}/location")
async def post_rider_location(
    rider_id: uuid.UUID,
    body: LocationPingRequest,
    principal: AuthPrincipal = Depends(require_roles(Role.RIDER, Role.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    _assert_rider_access(principal, rider_id)

    rider = (await db.execute(select(Rider).where(Rider.id == rider_id))).scalar_one_or_none()
    if not rider:
        raise AppError(404, "RIDER_NOT_FOUND", "Rider not found")

    await upsert_rider_location(rider_id, body.lat, body.lng)

    # Stream live location + updated ETA to any active orders assigned to this rider
    active_orders = (
        await db.execute(
            select(Order).where(
                Order.assigned_rider_id == rider_id,
                Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP]),
            )
        )
    ).scalars().all()

    for order in active_orders:
        if order.status == OrderStatus.PICKED_UP:
            dist_km = haversine_km(body.lat, body.lng, order.drop_lat, order.drop_lng)
        else:
            dist_km = haversine_km(body.lat, body.lng, order.pickup_lat, order.pickup_lng) + haversine_km(
                order.pickup_lat, order.pickup_lng, order.drop_lat, order.drop_lng
            )
        eta_seconds = compute_eta_seconds(dist_km)
        await redis_client.publish(
            f"order:track:{order.id}",
            json.dumps(
                {
                    "type": "location",
                    "order_id": str(order.id),
                    "rider_id": str(rider_id),
                    "lat": body.lat,
                    "lng": body.lng,
                    "eta_seconds": eta_seconds,
                }
            ),
        )

    return {"status": "ok", "rider_id": str(rider_id), "active_orders": len(active_orders)}


@router.get("/{rider_id}/offers")
async def list_rider_offers(
    rider_id: uuid.UUID,
    principal: AuthPrincipal = Depends(require_roles(Role.RIDER, Role.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    _assert_rider_access(principal, rider_id)
    now = datetime.now(timezone.utc)
    rows = (
        await db.execute(
            select(DeliveryOffer).where(
                DeliveryOffer.rider_id == rider_id,
                DeliveryOffer.status == OfferStatus.PENDING,
                DeliveryOffer.expires_at > now,
            )
        )
    ).scalars().all()
    return {
        "offers": [{"offer_id": str(r.id), "order_id": str(r.order_id)} for r in rows],
    }


@router.post("/{rider_id}/offers/{offer_id}/accept")
async def accept_offer(
    rider_id: uuid.UUID,
    offer_id: uuid.UUID,
    principal: AuthPrincipal = Depends(require_roles(Role.RIDER, Role.ADMIN)),
    db: AsyncSession = Depends(get_db),
):
    _assert_rider_access(principal, rider_id)
    now = datetime.now(timezone.utc)

    # First locate offer to derive deterministic lock order: orders -> riders -> delivery_offers
    probe = (await db.execute(select(DeliveryOffer).where(DeliveryOffer.id == offer_id))).scalar_one_or_none()
    if not probe or probe.rider_id != rider_id:
        raise AppError(404, "OFFER_NOT_FOUND", "Offer not found for this rider")

    order = (await db.execute(select(Order).where(Order.id == probe.order_id).with_for_update())).scalar_one()
    rider = (await db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())).scalar_one()
    offer = (await db.execute(select(DeliveryOffer).where(DeliveryOffer.id == offer_id).with_for_update())).scalar_one()

    if offer.status != OfferStatus.PENDING or offer.expires_at <= now:
        await db.rollback()
        raise AppError(409, "OFFER_EXPIRED", "Offer is no longer pending or has timed out")
    if order.assigned_rider_id is not None:
        await db.rollback()
        raise AppError(409, "ORDER_ALREADY_ASSIGNED", "Order was already assigned to another rider")
    if order.status != OrderStatus.READY:
        await db.rollback()
        raise AppError(409, "ORDER_NOT_READY", "Order is not in READY state")
    if rider.active_orders_count >= rider.capacity:
        await db.rollback()
        raise AppError(409, "RIDER_AT_CAPACITY", "Rider has reached maximum order capacity")

    offer.status = OfferStatus.ACCEPTED
    order.assigned_rider_id = rider.id
    rider.active_orders_count += 1

    await db.execute(
        update(DeliveryOffer)
        .where(
            DeliveryOffer.order_id == order.id,
            DeliveryOffer.id != offer.id,
            DeliveryOffer.status == OfferStatus.PENDING,
        )
        .values(status=OfferStatus.EXPIRED)
    )

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise AppError(409, "ORDER_ALREADY_ASSIGNED", "Concurrent assignment conflict") from exc

    loc = await get_rider_location(rider.id)
    await redis_client.publish(
        f"order:track:{order.id}",
        json.dumps(
            {
                "type": "rider_assigned",
                "order_id": str(order.id),
                "rider_id": str(rider.id),
                "lat": loc[0] if loc else None,
                "lng": loc[1] if loc else None,
            }
        ),
    )
    return {"status": "accepted", "order_id": str(order.id), "rider_id": str(rider.id)}