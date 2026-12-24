import asyncio
import hashlib
import hmac
import json
import random
import time
import uuid
import httpx

BASE_URL = "http://localhost:8000"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def sign_webhook(raw_body: bytes) -> str:
    ts = int(time.time())
    sig = hmac.new(WEBHOOK_SECRET.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


async def rider_ping_loop(client: httpx.AsyncClient, rider: dict, center_lat: float, center_lng: float, duration_s: float):
    end = time.monotonic() + duration_s
    lat = center_lat + random.uniform(-0.02, 0.02)
    lng = center_lng + random.uniform(-0.02, 0.02)
    headers = {"Authorization": f"Bearer {rider['token']}"}
    while time.monotonic() < end:
        lat += random.uniform(-0.001, 0.001)
        lng += random.uniform(-0.001, 0.001)
        try:
            await client.post(f"/api/riders/{rider['id']}/location", json={"lat": lat, "lng": lng}, headers=headers)
        except httpx.HTTPError:
            pass
        await asyncio.sleep(5.0)


async def run_simulation(
    num_riders: int = 100,
    num_orders: int = 200,
    ping_duration_s: float = 155.0,
    max_poll_s: float = 150.0,
):
    center = {"lat": 19.0760, "lng": 72.8777}
    run_id = uuid.uuid4().hex[:8]
    limits = httpx.Limits(max_connections=100, max_keepalive_connections=50)
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=30.0, limits=limits) as client:
        actors_resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": num_riders,
                "restaurants": 20,
                "customers": 50,
                "near": center,
                "rider_capacity": 2,
            },
        )
        actors_resp.raise_for_status()
        actors = actors_resp.json()

        seed_sem = asyncio.Semaphore(25)

        async def seed_rider(r: dict):
            headers = {"Authorization": f"Bearer {r['token']}"}
            async with seed_sem:
                resp = await client.post(
                    f"/api/riders/{r['id']}/location",
                    json={
                        "lat": center["lat"] + random.uniform(-0.02, 0.02),
                        "lng": center["lng"] + random.uniform(-0.02, 0.02),
                    },
                    headers=headers,
                )
                resp.raise_for_status()

        await asyncio.gather(*(seed_rider(r) for r in actors["riders"]))

        ping_tasks = [
            asyncio.create_task(rider_ping_loop(client, r, center["lat"], center["lng"], ping_duration_s))
            for r in actors["riders"]
        ]

        assigned_orders: set[str] = set()
        duplicate_assignments = 0
        conflict_count = 0
        poll_errors = 0
        non_empty_polls = 0
        setup_failures = 0
        state_lock = asyncio.Lock()
        create_sem = asyncio.Semaphore(30)
        poll_sem = asyncio.Semaphore(40)

        async def create_and_ready_order(idx: int):
            nonlocal setup_failures
            customer = actors["customers"][idx % len(actors["customers"])]
            restaurant = actors["restaurants"][idx % len(actors["restaurants"])]
            cust_headers = {
                "Authorization": f"Bearer {customer['token']}",
                "Idempotency-Key": f"sim-order-{run_id}-{idx}",
            }
            rest_headers = {"Authorization": f"Bearer {restaurant['token']}"}

            async with create_sem:
                order_resp = await client.post(
                    "/api/orders",
                    json={
                        "restaurant_id": restaurant["id"],
                        "total": "300.00",
                        "pickup": {
                            "lat": center["lat"] + random.uniform(-0.008, 0.008),
                            "lng": center["lng"] + random.uniform(-0.008, 0.008),
                        },
                        "dropoff": {"lat": center["lat"] - 0.005, "lng": center["lng"] - 0.005},
                    },
                    headers=cust_headers,
                )
                order_resp.raise_for_status()
                order_id = order_resp.json()["id"]

                raw_wh = json.dumps(
                    {
                        "id": f"evt-sim-{run_id}-{idx}",
                        "type": "payment.succeeded",
                        "data": {"order_id": order_id, "amount": "300.00"},
                    }
                ).encode("utf-8")
                wh_resp = await client.post(
                    "/api/payments/webhook",
                    content=raw_wh,
                    headers={"X-Signature": sign_webhook(raw_wh)},
                )
                if idx < 5 or wh_resp.status_code >= 400:
                    print(f"[webhook {idx}] {wh_resp.status_code}: {wh_resp.text}")
                if wh_resp.status_code >= 400:
                    async with state_lock:
                        setup_failures += 1
                    return

                for target_status in ("ACCEPTED", "READY"):
                    st_resp = await client.post(
                        f"/api/orders/{order_id}/status",
                        json={"status": target_status},
                        headers=rest_headers,
                    )
                    if st_resp.status_code >= 400:
                        async with state_lock:
                            setup_failures += 1
                        if setup_failures <= 5:
                            print(f"[status {idx} -> {target_status}] {st_resp.status_code}: {st_resp.text}")
                        return

        t0 = time.monotonic()
        await asyncio.gather(*(create_and_ready_order(i) for i in range(num_orders)))

        rider_accepted_count = {r["id"]: 0 for r in actors["riders"]}

        async def poll_rider(r: dict):
            nonlocal duplicate_assignments, conflict_count, poll_errors, non_empty_polls
            if rider_accepted_count[r["id"]] >= r["capacity"]:
                return 0

            headers = {"Authorization": f"Bearer {r['token']}"}
            async with poll_sem:
                try:
                    resp = await client.get(f"/api/riders/{r['id']}/offers", headers=headers)
                except httpx.HTTPError:
                    async with state_lock:
                        poll_errors += 1
                    return 0

                if resp.status_code != 200:
                    async with state_lock:
                        poll_errors += 1
                    return 0

                offers = resp.json().get("offers", [])
                if offers:
                    async with state_lock:
                        non_empty_polls += 1

                for offer in offers:
                    try:
                        acc = await client.post(
                            f"/api/riders/{r['id']}/offers/{offer['offer_id']}/accept",
                            headers=headers,
                        )
                    except httpx.HTTPError:
                        async with state_lock:
                            poll_errors += 1
                        continue

                    if acc.status_code == 200:
                        oid = acc.json()["order_id"]
                        async with state_lock:
                            if oid in assigned_orders:
                                duplicate_assignments += 1
                            assigned_orders.add(oid)
                            rider_accepted_count[r["id"]] += 1
                        if rider_accepted_count[r["id"]] >= r["capacity"]:
                            break
                    elif acc.status_code == 409:
                        async with state_lock:
                            conflict_count += 1
                return len(offers)

        deadline = time.monotonic() + max_poll_s
        while time.monotonic() < deadline and len(assigned_orders) < num_orders:
            await asyncio.gather(*(poll_rider(r) for r in actors["riders"]))
            await asyncio.sleep(0.25)

        elapsed = time.monotonic() - t0
        for task in ping_tasks:
            task.cancel()
        await asyncio.gather(*ping_tasks, return_exceptions=True)

        rider_capacity = {r["id"]: r["capacity"] for r in actors["riders"]}
        over_capacity = [
            rid for rid, cnt in rider_accepted_count.items() if cnt > rider_capacity.get(rid, 2)
        ]
        print(
            f"Simulated {num_orders} orders & {num_riders} riders in {elapsed:.1f}s | "
            f"assigned={len(assigned_orders)} | non_empty_polls={non_empty_polls} | "
            f"setup_failures={setup_failures} | duplicates={duplicate_assignments} | "
            f"over_capacity={len(over_capacity)} | conflicts={conflict_count} | errors={poll_errors}"
        )


if __name__ == "__main__":
    asyncio.run(run_simulation())