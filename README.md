# tomato-live

FastAPI, PostgreSQL, and Redis (GEO/PubSub) order dispatch and tracking backend.

## Run
```bash
cp .env.example .env
docker compose up -d --build
pytest -q