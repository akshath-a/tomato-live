# Tomato Live — Architecture

## 1. High-Level System Flow

```text
Client / Simulator
   │
   ├── POST /api/orders (Idempotency-Key) ──► FastAPI Order API ──► PostgreSQL
   ├── POST /api/payments/webhook (HMAC)  ──► Webhook Verifier  ──► Order ACCEPTED
   ├── POST /api/riders/:id/location (5s) ──► Redis GEO + 60s TTL heartbeat
   └── GET  /api/orders/:id/track (SSE)   ◄── Redis Pub/Sub ◄── Location / Status Events
                                                   ▲
Order READY ──► Dispatch Queue ──► Async Dispatch Worker ──► Nearest Online Rider Offer (30s timeout)
```

## 2. Core Components

| Component | Technology | Responsibility |
| :--- | :--- | :--- |
| **Order & Auth API** | FastAPI, JWT | Role-based auth (`customer`, `restaurant`, `rider`, `admin`), input validation, uniform error responses, idempotent order creation, and state machine transitions. |
| **Primary Store** | PostgreSQL | Source of truth for orders, state transitions, users/riders, payment events, and `delivery_offers`. |
| **Location & Pub/Sub** | Redis (GEO + Pub/Sub) | Absorbs 5-second rider location pings, tracks 60s liveness/offline cutoff, and broadcasts live tracking + ETA updates. |
| **Async Dispatch Worker** | Queue-driven background worker | Keeps dispatch out of the HTTP request lifecycle; matches `READY` orders to the nearest eligible rider within capacity limits and handles 30s offer expiry/re-offer. |
| **AI Support** | `POST /api/support/ask` | Grounded tool-calling over live order data (*"where is my order?"*, *"why is it late?"*) plus delay classification for ops—never fabricates statuses. |

---

## 3. Data Model Overview

* **`orders`**: `id`, `customer_id`, `restaurant_id`, `rider_id` (nullable until accepted), `status` (`PLACED` → `ACCEPTED` → `READY` → `PICKED_UP` → `DELIVERED` / `CANCELLED`), `total`, and idempotency key tracking.
* **`delivery_offers`**: `id` (`offer_id`), `order_id`, `rider_id`, `status` (`PENDING`, `ACCEPTED`, `EXPIRED`, `REJECTED`), and expiry deadline (30s window).
* **Riders (PostgreSQL + Redis)**: Capacity / active load count in Postgres; latest coordinates in Redis `GEO` set plus a 60-second heartbeat/last-seen key for offline detection.

---

## 4. Key Engineering Trade-offs

* **Deterministic Locking (`Order` → `Rider` → `DeliveryOffer`)**
  * **Why:** Eliminates deadlocks and race conditions under parallel dispatch. Concurrent accepts cannot assign two riders to one order or push a rider past `rider_capacity`.
* **Redis GEO + 60s Silence Cutoff vs. Polling PostgreSQL**
  * **Why:** Writing 5s pings for 100+ riders directly to Postgres creates heavy write amplification. Redis `GEO` handles high-frequency writes and nearest-rider radius queries cheaply, while a 60s cutoff drops silent riders from dispatch eligibility.
* **30s Offer Timeout with Atomic Re-validation**
  * **Why:** Prevents stalled orders when a rider ignores an offer. If a rider accepts after timeout/expiry, the server checks status and deadline atomically and returns a conflict without mutating the order or rider load.
* **Redis Pub/Sub + SSE for Live Tracking**
  * **Why:** Clients receive real-time rider coordinates, order status, and updated ETA without polling the database.
* **Signed & Idempotent Payment Webhooks**
  * **Why:** Verifies `X-Signature: t=<unix>,v1=<hmac-sha256>` against `WEBHOOK_SECRET` and rejects forged/replayed events; orders only transition to `ACCEPTED` after `payment.succeeded`.
