# tomato-live

FastAPI, PostgreSQL, and Redis (GEO/PubSub) order dispatch and tracking backend.

## Run
```bash
cp .env.example .env
docker compose up -d --build
pytest -q
python scripts/simulate.py
```

## Environment
- `DATABASE_URL`
- `REDIS_URL`
- `WEBHOOK_SECRET` (`whsec_aiopen_r2_test`)
- `ENABLE_EVAL_HOOKS`

## Architecture & Tracking
- Dispatch queue: `dispatch:queue` (list) and `dispatch:offer_expiries` (ZSET) with `Order -> Rider -> DeliveryOffer` lock order; riders silent >60s are offline.
- Tracking stream: `GET /api/orders/:id/track` (SSE/WS snapshot + Redis Pub/Sub).
- Eval & support: `POST /api/eval/actors`, `GET /api/riders/:id/offers` (`{"offers": [{"offer_id", "order_id"}]}`), `POST /api/support/ask`, `GET /docs`.
