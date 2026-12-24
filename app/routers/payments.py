from fastapi import APIRouter, Depends, Header, Request
from sqlalchemy.ext.asyncio import AsyncSession
from app.database import get_db
from app.errors import AppError
from app.schemas import PaymentWebhookPayload
from app.services.payments import process_payment_webhook, verify_webhook_signature

router = APIRouter(prefix="/api/payments", tags=["payments"])


@router.post("/webhook")
async def payment_webhook(
    request: Request,
    x_signature: str | None = Header(default=None, alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
):
    raw_body = await request.body()
    verify_webhook_signature(raw_body, x_signature)

    try:
        payload = PaymentWebhookPayload.model_validate_json(raw_body)
    except Exception as exc:
        raise AppError(422, "INVALID_WEBHOOK_PAYLOAD", "Malformed webhook JSON body") from exc

    return await process_payment_webhook(db, payload)