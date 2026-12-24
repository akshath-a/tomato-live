# app/main.py
import asyncio
from contextlib import asynccontextmanager
from fastapi import FastAPI
from app.core.rate_limit import RedisRateLimitMiddleware
from app.database import engine
from app.errors import register_error_handlers
from app.models import Base
from app.redis_client import redis_client
from app.routers import eval as eval_router
from app.routers import orders, payments, riders, support
from app.services.dispatch_worker import dispatch_worker_loop, offer_timeout_sweeper_loop

import logging

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    stop_event = asyncio.Event()
    worker_tasks = [
        asyncio.create_task(dispatch_worker_loop(stop_event))
        for _ in range(4)
    ]
    sweeper_task = asyncio.create_task(offer_timeout_sweeper_loop(stop_event))

    try:
        yield
    finally:
        stop_event.set()
        await asyncio.gather(*worker_tasks, sweeper_task, return_exceptions=True)
        await redis_client.aclose()
        await engine.dispose()


app = FastAPI(title="Tomato Live API", version="1.0.0", docs_url="/docs", lifespan=lifespan)
register_error_handlers(app)
app.add_middleware(RedisRateLimitMiddleware)


@app.get("/health")
async def health():
    return {"status": "ok"}


app.include_router(orders.router)
app.include_router(riders.router)
app.include_router(payments.router)
app.include_router(support.router)
app.include_router(eval_router.router)