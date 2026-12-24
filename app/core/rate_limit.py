# app/core/rate_limit.py
import time
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from app.errors import error_response
from app.redis_client import redis_client


class RedisRateLimitMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        if path in {"/docs", "/openapi.json", "/health"}:
            return await call_next(request)

        client_ip = request.client.host if request.client else "unknown"
        auth = request.headers.get("authorization", "")
        actor_key = auth[-24:] if auth else client_ip

        is_location_ping = path.endswith("/location") and request.method == "POST"
        limit = 1200 if is_location_ping else 5000
        window_seconds = 60

        bucket = int(time.time() // window_seconds)
        key = f"rl:{'loc' if is_location_ping else 'api'}:{actor_key}:{bucket}"

        try:
            count = await redis_client.incr(key)
            if count == 1:
                await redis_client.expire(key, window_seconds + 5)
            if count > limit:
                return error_response(
                    429,
                    "RATE_LIMITED",
                    "Rate limit exceeded",
                    {"limit_per_minute": limit, "path": path},
                )
        except Exception:
            # Fail open if Redis is temporarily unreachable during startup
            pass

        return await call_next(request)