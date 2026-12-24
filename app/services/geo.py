import math
import uuid
from app.config import settings
from app.redis_client import redis_client

RIDERS_GEO_KEY = "riders:geo"


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    radius_km = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lng2 - lng1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * radius_km * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def compute_eta_seconds(distance_km: float) -> int:
    speed_km_per_sec = max(settings.avg_speed_kmh, 1.0) / 3600.0
    return max(1, int(distance_km / speed_km_per_sec))


async def upsert_rider_location(rider_id: uuid.UUID, lat: float, lng: float) -> None:
    rider_key = str(rider_id)
    async with redis_client.pipeline(transaction=False) as pipe:
        pipe.geoadd(RIDERS_GEO_KEY, [lng, lat, rider_key])
        pipe.setex(f"rider:alive:{rider_key}", settings.rider_alive_ttl_seconds, "1")
        pipe.hset(f"rider:loc:{rider_key}", mapping={"lat": str(lat), "lng": str(lng)})
        await pipe.execute()


async def get_rider_location(rider_id: uuid.UUID) -> tuple[float, float] | None:
    data = await redis_client.hgetall(f"rider:loc:{rider_id}")
    if not data or "lat" not in data or "lng" not in data:
        return None
    return float(data["lat"]), float(data["lng"])


async def is_rider_online(rider_id: uuid.UUID) -> bool:
    return bool(await redis_client.exists(f"rider:alive:{rider_id}"))


async def find_candidate_riders(
    lat: float,
    lng: float,
    radius_km: float,
    count: int = 25,
) -> list[tuple[uuid.UUID, float]]:
    results = await redis_client.geosearch(
        RIDERS_GEO_KEY,
        longitude=lng,
        latitude=lat,
        radius=radius_km,
        unit="km",
        sort="ASC",
        count=count,
        withdist=True,
    )
    online: list[tuple[uuid.UUID, float]] = []
    stale_members: list[str] = []

    for member, dist in results:
        if await redis_client.exists(f"rider:alive:{member}"):
            online.append((uuid.UUID(member), float(dist)))
        else:
            stale_members.append(member)

    if stale_members:
        await redis_client.zrem(RIDERS_GEO_KEY, *stale_members)

    return online