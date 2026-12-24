# app/routers/support.py
import uuid
from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import AuthPrincipal, get_current_user
from app.database import get_db
from app.services.ai_support import answer_support_question

router = APIRouter(prefix="/api/support", tags=["support"])


class SupportAskRequest(BaseModel):
    question: str = Field(..., min_length=1)
    order_id: uuid.UUID | None = None


@router.post("/ask")
async def ask_support(
    body: SupportAskRequest,
    _principal: AuthPrincipal = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    return await answer_support_question(db, body.question, body.order_id)