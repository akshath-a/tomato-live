import asyncio
from datetime import datetime, timedelta, timezone
import json
import logging
import random
import uuid
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from app.config import settings
from app.database import AsyncSessionLocal
from app.models import DeliveryOffer, OfferStatus, Order, OrderStatus, Rider
from app.redis_client import redis_client
from app.services.geo import find_candidate_riders

logger = logging.getLogger(__name__)

DISPATCH_QUEUE_KEY = "dispatch:queue"
DISPATCH_DLQ_KEY = "dispatch:dlq"
OFFER_EXPIRIES_ZSET = "dispatch:offer_expiries"
MAX_PENDING_OFFERS_PER_RIDER = 3
MAX_DISPATCH_ATTEMPTS = 40
EXCLUSION_RESET_ATTEMPT = 2


def _is_deadlock(exc: BaseException) -> bool:
    cur: BaseException | None = exc
    seen: set[int] = set()
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        sqlstate = getattr(cur, "sqlstate", None) or getattr(getattr(cur, "orig", None), "sqlstate", None)
        if sqlstate == "40P01":
            return True
        cur = getattr(cur, "__cause__", None) or getattr(cur, "__context__", None) or getattr(cur, "orig", None)
    return False


async def _requeue_order(order_id: uuid.UUID, next_attempt: int, delay_s: float = 0.0, reason: str = "") -> None:
    if next_attempt > MAX_DISPATCH_ATTEMPTS:
        logger.warning("Dropping order %s to DLQ after attempt %s (%s)", order_id, next_attempt - 1, reason)
        await redis_client.rpush(DISPATCH_DLQ_KEY, f"{order_id}:{next_attempt - 1}:{reason}")
        return
    if delay_s > 0:
        await asyncio.sleep(delay_s)
    await redis_client.rpush(DISPATCH_QUEUE_KEY, f"{order_id}:{next_attempt}")


async def dispatch_order(order_id: uuid.UUID, attempt: int = 1) -> None:
    now = datetime.now(timezone.utc)

    async with AsyncSessionLocal() as db:
        order = (await db.execute(select(Order).where(Order.id == order_id))).scalar_one_or_none()
        if not order or order.status != OrderStatus.READY or order.assigned_rider_id is not None:
            return

        active_pending_riders = set(
            (
                await db.execute(
                    select(DeliveryOffer.rider_id).where(
                        DeliveryOffer.order_id == order.id,
                        DeliveryOffer.status == OfferStatus.PENDING,
                        DeliveryOffer.expires_at > now,
                    )
                )
            ).scalars().all()
        )
        if active_pending_riders:
            return

        if attempt < EXCLUSION_RESET_ATTEMPT:
            prior_offers = (
                await db.execute(select(DeliveryOffer.rider_id).where(DeliveryOffer.order_id == order.id))
            ).scalars().all()
            excluded_riders = set(prior_offers)
        else:
            excluded_riders = set()

        pending_counts = dict(
            (
                await db.execute(
                    select(DeliveryOffer.rider_id, func.count(DeliveryOffer.id))
                    .where(
                        DeliveryOffer.status == OfferStatus.PENDING,
                        DeliveryOffer.expires_at > now,
                    )
                    .group_by(DeliveryOffer.rider_id)
                )
            ).all()
        )
        pickup_lat, pickup_lng = order.pickup_lat, order.pickup_lng

    radii = [2.0, 5.0, 10.0, 25.0]
    radius_km = radii[min(attempt - 1, len(radii) - 1)]
    candidates = await find_candidate_riders(pickup_lat, pickup_lng, radius_km=radius_km, count=100)

    eligible_candidates = [
        (rider_id, dist)
        for rider_id, dist in candidates
        if rider_id not in excluded_riders
        and pending_counts.get(rider_id, 0) < MAX_PENDING_OFFERS_PER_RIDER
    ]

    if not eligible_candidates:
        eligible_candidates = [(rider_id, dist) for rider_id, dist in candidates]

    buckets: dict[int, list[tuple[uuid.UUID, float]]] = {}
    for rider_id, dist in eligible_candidates:
        bucket = int(dist * 2)
        buckets.setdefault(bucket, []).append((rider_id, dist))
    ordered_candidates: list[uuid.UUID] = []
    for bucket in sorted(buckets):
        group = buckets[bucket]
        random.shuffle(group)
        ordered_candidates.extend(rider_id for rider_id, _ in group)

    offer: DeliveryOffer | None = None
    chosen_rider_id: uuid.UUID | None = None
    requeue_delay = 0.0

    async with AsyncSessionLocal() as db:
        locked_order = (
            await db.execute(select(Order).where(Order.id == order_id).with_for_update())
        ).scalar_one_or_none()
        if not locked_order or locked_order.status != OrderStatus.READY or locked_order.assigned_rider_id is not None:
            return

        for rider_id in ordered_candidates:
            rider = (
                await db.execute(
                    select(Rider)
                    .where(Rider.id == rider_id)
                    .with_for_update(skip_locked=True)
                )
            ).scalar_one_or_none()
            if rider and rider.is_online and rider.active_orders_count < rider.capacity:
                expires_at = datetime.now(timezone.utc) + timedelta(seconds=settings.offer_ttl_seconds)
                offer = DeliveryOffer(
                    order_id=locked_order.id,
                    rider_id=rider.id,
                    status=OfferStatus.PENDING,
                    expires_at=expires_at,
                )
                db.add(offer)
                await db.commit()
                await db.refresh(offer)
                chosen_rider_id = rider.id
                break

        if offer is None:
            await db.rollback()
            requeue_delay = min(0.25 + 0.1 * attempt, 1.25) + random.uniform(0.0, 0.2)

    if offer is not None and chosen_rider_id is not None:
        await redis_client.zadd(OFFER_EXPIRIES_ZSET, {str(offer.id): offer.expires_at.timestamp()})
        await redis_client.publish(
            f"order:track:{order_id}",
            json.dumps(
                {
                    "type": "offer_sent",
                    "order_id": str(order_id),
                    "offer_id": str(offer.id),
                    "rider_id": str(chosen_rider_id),
                }
            ),
        )
        return

    await _requeue_order(order_id, attempt + 1, delay_s=requeue_delay, reason="no_eligible_rider")


async def dispatch_worker_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        item = await redis_client.blpop(DISPATCH_QUEUE_KEY, timeout=1)
        if not item:
            continue
        _key, raw_payload = item
        if ":" in raw_payload:
            raw_id, raw_attempt = raw_payload.rsplit(":", 1)
            attempt = int(raw_attempt)
        else:
            raw_id, attempt = raw_payload, 1

        order_id = uuid.UUID(raw_id)
        try:
            await dispatch_order(order_id, attempt=attempt)
        except DBAPIError as exc:
            if _is_deadlock(exc):
                logger.warning("Deadlock on order %s (attempt %s), re-queueing", order_id, attempt)
                await _requeue_order(
                    order_id,
                    attempt + 1,
                    delay_s=random.uniform(0.05, 0.25),
                    reason="deadlock",
                )
            else:
                logger.exception("DB error dispatching order %s", raw_payload)
                await _requeue_order(order_id, attempt + 1, delay_s=0.5, reason="db_error")
        except Exception:
            logger.exception("Dispatch worker failed for payload %s", raw_payload)
            await _requeue_order(order_id, attempt + 1, delay_s=0.5, reason="worker_error")


async def offer_timeout_sweeper_loop(stop_event: asyncio.Event) -> None:
    while not stop_event.is_set():
        try:
            now_ts = datetime.now(timezone.utc).timestamp()
            expired_ids = await redis_client.zrangebyscore(OFFER_EXPIRIES_ZSET, "-inf", now_ts, start=0, num=100)
            for offer_id_str in expired_ids:
                await redis_client.zrem(OFFER_EXPIRIES_ZSET, offer_id_str)
                offer_id = uuid.UUID(offer_id_str)

                async with AsyncSessionLocal() as db:
                    offer = (
                        await db.execute(select(DeliveryOffer).where(DeliveryOffer.id == offer_id).with_for_update())
                    ).scalar_one_or_none()
                    if not offer or offer.status != OfferStatus.PENDING:
                        continue

                    offer.status = OfferStatus.EXPIRED
                    order = (
                        await db.execute(select(Order).where(Order.id == offer.order_id).with_for_update())
                    ).scalar_one_or_none()
                    prior_count = (
                        await db.execute(
                            select(func.count(DeliveryOffer.id)).where(DeliveryOffer.order_id == offer.order_id)
                        )
                    ).scalar_one()
                    await db.commit()

                    if order and order.status == OrderStatus.READY and order.assigned_rider_id is None:
                        next_attempt = min(prior_count + 1, MAX_DISPATCH_ATTEMPTS)
                        await redis_client.rpush(DISPATCH_QUEUE_KEY, f"{order.id}:{next_attempt}")
        except Exception:
            logger.exception("Offer timeout sweeper error")
        await asyncio.sleep(1.0)