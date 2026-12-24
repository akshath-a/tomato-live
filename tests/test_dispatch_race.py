import asyncio
import hashlib
import hmac
import json
import time
import httpx
import pytest

BASE_URL = "http://localhost:8000"
WEBHOOK_SECRET = "whsec_aiopen_r2_test"


def sign_webhook(raw_body: bytes, timestamp: int | None = None, secret: str = WEBHOOK_SECRET) -> str:
    ts = timestamp if timestamp is not None else int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


@pytest.mark.asyncio
async def test_idempotency_payment_and_parallel_accept_race():
    async with httpx.AsyncClient(base_url=BASE_URL, timeout=15.0) as client:
        actors_resp = await client.post(
            "/api/eval/actors",
            json={
                "riders": 5,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": 19.0760, "lng": 72.8777},
                "rider_capacity": 2,
            },
        )
        assert actors_resp.status_code == 200
        actors = actors_resp.json()
        customer = actors["customers"][0]
        restaurant = actors["restaurants"][0]
        riders = actors["riders"]

        order_payload = {
            "restaurant_id": restaurant["id"],
            "total": "250.00",
            "pickup": {"lat": 19.0760, "lng": 72.8777},
            "dropoff": {"lat": 19.0850, "lng": 72.8820},
        }
        headers = {"Authorization": f"Bearer {customer['token']}", "Idempotency-Key": "idem-race-1"}

        r1 = await client.post("/api/orders", json=order_payload, headers=headers)
        r2 = await client.post("/api/orders", json=order_payload, headers=headers)
        assert r1.status_code == 201 and r2.status_code == 201
        assert r1.json()["id"] == r2.json()["id"]
        order_id = r1.json()["id"]

        # Unpaid accept must fail with 409
        unpaid = await client.post(
            f"/api/orders/{order_id}/status",
            json={"status": "ACCEPTED"},
            headers={"Authorization": f"Bearer {restaurant['token']}"},
        )
        assert unpaid.status_code == 409

        # Forged webhook must fail with 401
        webhook_body = json.dumps(
            {"id": f"evt_{order_id}", "type": "payment.succeeded", "data": {"order_id": order_id, "amount": "250.00"}}
        ).encode("utf-8")
        bad_sig = await client.post(
            "/api/payments/webhook",
            content=webhook_body,
            headers={"X-Signature": f"t={int(time.time())},v1=deadbeef"},
        )
        assert bad_sig.status_code == 401

        # Valid signed webhook + replay idempotency
        good_sig_header = sign_webhook(webhook_body)
        ok_wh = await client.post(
            "/api/payments/webhook",
            content=webhook_body,
            headers={"X-Signature": good_sig_header},
        )
        assert ok_wh.status_code == 200
        replay_wh = await client.post(
            "/api/payments/webhook",
            content=webhook_body,
            headers={"X-Signature": good_sig_header},
        )
        assert replay_wh.status_code == 200
        assert replay_wh.json()["status"] == "duplicate_ignored"

        # ACCEPTED -> READY triggers async dispatch
        rest_headers = {"Authorization": f"Bearer {restaurant['token']}"}
        assert (await client.post(f"/api/orders/{order_id}/status", json={"status": "ACCEPTED"}, headers=rest_headers)).status_code == 200
        assert (await client.post(f"/api/orders/{order_id}/status", json={"status": "READY"}, headers=rest_headers)).status_code == 200

        # Wait briefly for worker to create offer
        offer_rider = None
        offer_id = None
        for _ in range(20):
            for rider in riders:
                resp = await client.get(
                    f"/api/riders/{rider['id']}/offers",
                    headers={"Authorization": f"Bearer {rider['token']}"},
                )
                offers = resp.json()["offers"]
                matched = [o for o in offers if o["order_id"] == order_id]
                if matched:
                    offer_rider = rider
                    offer_id = matched[0]["offer_id"]
                    break
            if offer_id:
                break
            await asyncio.sleep(0.25)

        assert offer_id is not None and offer_rider is not None

        # 20 parallel accepts on the same offer -> exactly 1 succeeds (200), others get 409
        async def try_accept():
            return await client.post(
                f"/api/riders/{offer_rider['id']}/offers/{offer_id}/accept",
                headers={"Authorization": f"Bearer {offer_rider['token']}"},
            )

        results = await asyncio.gather(*(try_accept() for _ in range(20)))
        statuses = [res.status_code for res in results]
        assert statuses.count(200) == 1
        assert all(s == 409 for s in statuses if s != 200)