from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import uuid
import jwt
from fastapi import Depends, Query, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from app.config import settings
from app.errors import AppError
from app.models import Role

bearer_scheme = HTTPBearer(auto_error=False)


@dataclass
class AuthPrincipal:
    user_id: uuid.UUID
    role: Role
    profile_id: uuid.UUID | None = None  # rider_id or restaurant_id when applicable


def create_access_token(user_id: uuid.UUID, role: Role, profile_id: uuid.UUID | None = None) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "role": role.value,
        "profile_id": str(profile_id) if profile_id else None,
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=settings.jwt_expire_minutes)).timestamp()),
    }
    return jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> AuthPrincipal:
    try:
        payload = jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])
        user_id = uuid.UUID(payload["sub"])
        role = Role(payload["role"])
        profile_raw = payload.get("profile_id")
        profile_id = uuid.UUID(profile_raw) if profile_raw else None
        return AuthPrincipal(user_id=user_id, role=role, profile_id=profile_id)
    except Exception as exc:
        raise AppError(401, "INVALID_TOKEN", "Invalid or expired bearer token") from exc


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Security(bearer_scheme),
    token_query: str | None = Query(default=None, alias="token"),
) -> AuthPrincipal:
    raw = credentials.credentials if credentials else token_query
    if not raw:
        raise AppError(401, "MISSING_TOKEN", "Authentication required")
    return decode_token(raw)


def require_roles(*allowed: Role):
    allowed_set = set(allowed)

    async def _checker(principal: AuthPrincipal = Depends(get_current_user)) -> AuthPrincipal:
        if principal.role not in allowed_set:
            raise AppError(403, "FORBIDDEN", f"Role '{principal.role.value}' is not allowed")
        return principal

    return _checker