from fastapi import APIRouter, Depends
import random
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from app.auth import create_access_token
from app.config import settings
from app.database import get_db
from app.errors import AppError
from app.models import Restaurant, Rider, Role, User
from app.schemas import Coord
from app.services.geo import upsert_rider_location

router = APIRouter(prefix="/api/eval", tags=["eval"])


class EvalActorsRequest(BaseModel):
    riders: int = Field(..., ge=0, le=500)
    restaurants: int = Field(..., ge=0, le=500)
    customers: int = Field(..., ge=0, le=500)
    near: Coord
    rider_capacity: int = Field(default=2, ge=1, le=10)


@router.post("/actors")
async def seed_eval_actors(body: EvalActorsRequest, db: AsyncSession = Depends(get_db)):
    if not settings.enable_eval_hooks:
        raise AppError(404, "NOT_FOUND", "Eval hooks are disabled")

    rider_items = []
    restaurant_items = []
    customer_items = []

    for i in range(body.riders):
        user = User(role=Role.RIDER)
        db.add(user)
        await db.flush()

        rider = Rider(user_id=user.id, capacity=body.rider_capacity, active_orders_count=0, is_online=True)
        db.add(rider)
        await db.flush()

        # Seed within ~0.02 deg (~2 km) of `near`
        lat = body.near.lat + random.uniform(-0.02, 0.02)
        lng = body.near.lng + random.uniform(-0.02, 0.02)
        rider.last_lat = lat
        rider.last_lng = lng
        await upsert_rider_location(rider.id, lat, lng)

        token = create_access_token(user.id, Role.RIDER, profile_id=rider.id)
        rider_items.append({"id": str(rider.id), "token": token, "capacity": rider.capacity})

    for _ in range(body.restaurants):
        user = User(role=Role.RESTAURANT)
        db.add(user)
        await db.flush()

        lat = body.near.lat + random.uniform(-0.02, 0.02)
        lng = body.near.lng + random.uniform(-0.02, 0.02)
        restaurant = Restaurant(user_id=user.id, lat=lat, lng=lng)
        db.add(restaurant)
        await db.flush()

        token = create_access_token(user.id, Role.RESTAURANT, profile_id=restaurant.id)
        restaurant_items.append({"id": str(restaurant.id), "token": token})

    for _ in range(body.customers):
        user = User(role=Role.CUSTOMER)
        db.add(user)
        await db.flush()

        token = create_access_token(user.id, Role.CUSTOMER)
        customer_items.append({"id": str(user.id), "token": token})

    await db.commit()
    return {
        "riders": rider_items,
        "restaurants": restaurant_items,
        "customers": customer_items,
    }