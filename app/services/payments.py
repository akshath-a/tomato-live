import hashlib
import hmac
import time
from decimal import Decimal
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.config import settings
from app.errors import AppError
from app.models import Order, PaymentStatus, WebhookEvent
from app.schemas import PaymentWebhookPayload


def verify_webhook_signature(raw_body: bytes, signature_header: str | None) -> None:
    if not signature_header:
        raise AppError(401, "MISSING_SIGNATURE", "Missing X-Signature header")

    parts: dict[str, str] = {}
    for item in signature_header.split(","):
        if "=" in item:
            k, v = item.strip().split("=", 1)
            parts[k] = v

    t_str = parts.get("t")
    v1 = parts.get("v1")
    if not t_str or not v1:
        raise AppError(401, "INVALID_SIGNATURE_FORMAT", "Expected t=<unix>,v1=<hex>")

    try:
        timestamp = int(t_str)
    except ValueError as exc:
        raise AppError(401, "INVALID_TIMESTAMP", "Signature timestamp must be integer seconds") from exc

    if abs(int(time.time()) - timestamp) > settings.webhook_max_age_seconds:
        raise AppError(401, "STALE_SIGNATURE", "Webhook timestamp outside allowed tolerance")

    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected = hmac.new(
        settings.webhook_secret.encode("utf-8"),
        signed_payload,
        hashlib.sha256,
    ).hexdigest()

    if not hmac.compare_digest(expected, v1):
        raise AppError(401, "INVALID_SIGNATURE", "HMAC signature mismatch")


async def process_payment_webhook(db: AsyncSession, payload: PaymentWebhookPayload) -> dict:
    # Idempotency guard: record event_id before mutating order state
    db.add(WebhookEvent(event_id=payload.id, event_type=payload.type))
    try:
        await db.flush()
    except IntegrityError:
        await db.rollback()
        return {"status": "duplicate_ignored", "event_id": payload.id}

    if payload.type != "payment.succeeded":
        await db.commit()
        return {"status": "ignored", "event_type": payload.type}

    result = await db.execute(select(Order).where(Order.id == payload.data.order_id).with_for_update())
    order = result.scalar_one_or_none()
    if not order:
        await db.rollback()
        raise AppError(404, "ORDER_NOT_FOUND", "Order referenced by payment webhook does not exist")

    if Decimal(str(payload.data.amount)) != order.total:
        await db.rollback()
        raise AppError(409, "AMOUNT_MISMATCH", "Webhook amount does not match order total")

    order.payment_status = PaymentStatus.SUCCEEDED
    await db.commit()
    return {"status": "processed", "order_id": str(order.id), "payment_status": order.payment_status.value}