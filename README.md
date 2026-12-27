# Tomato Live

Order dispatch, live tracking, payment webhook, and grounded AI support backend built with **FastAPI**, **SQLAlchemy (PostgreSQL / SQLite fallback)**, and **Redis (with in-memory fallback)**.

**Swagger / OpenAPI Docs:** https://tomato-live-backend-axn3.onrender.com/docs

## Features

- **M1 Auth & Roles**: JWT auth (`customer`, `restaurant`, `rider`, `admin`) and uniform error envelope `{"error": {"code": "...", "message": "..."}}`.
- **M2 Order State Machine**: Strict `PLACED -> ACCEPTED -> READY -> PICKED_UP -> DELIVERED` (+ `CANCELLED` before pickup), `409 Conflict` on illegal transitions, and idempotent `POST /api/orders` via `Idempotency-Key`.
- **M3 Rider Location Store**: `POST /api/riders/{id}/location` stored in Redis GEO (or in-memory Haversine fallback) with a 60-second offline cutoff.
- **M4 Async Dispatch Worker**: `READY` orders enqueue asynchronously; a background worker offers to the nearest online rider under capacity with a 30-second TTL, automatic fallback to the next rider on timeout/rejection, and atomic concurrency-safe acceptance.
- **M5 Live Tracking (SSE)**: `GET /api/orders/{id}/track` streams live order status, rider coordinates, and dynamic ETA over Server-Sent Events.
- **M6 Payment Webhook**: `POST /api/payments/webhook` verifies `X-Signature` (`t=<ts>,v1=<hmac-sha256>`), rejects forged signatures (`401`) and replayed event IDs (`409`), and transitions `PLACED -> ACCEPTED` on `payment.succeeded`.
- **M7 Grounded AI Support**: `POST /api/support/ask` uses real DB & rider location diagnostics with tool calling (or deterministic grounded fallback if `OPENAI_API_KEY` is unset) and classifies `delay_reason`.
- **Eval Hook**: `POST /api/eval/actors` enabled when `ENABLE_EVAL_HOOKS=true`.

## Quick Start (Local)

Runs out of the box with SQLite and in-memory Redis fallback when `DATABASE_URL` and `REDIS_URL` are unset:

```bash
pip install -r requirements.txt
cp .env.example .env
# Optional: enable test hook
export ENABLE_EVAL_HOOKS=true   # PowerShell: $env:ENABLE_EVAL_HOOKS="true"
uvicorn app.main:app --reload
```

- Health check: `GET http://127.0.0.1:8000/health`
- Interactive OpenAPI docs: `http://127.0.0.1:8000/docs`

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `DATABASE_URL` | `sqlite:///./tomato_live.db` | PostgreSQL connection string (or SQLite fallback) |
| `REDIS_URL` | *(empty — in-memory fallback)* | Redis URL for locks, GEO, and dispatch queue |
| `JWT_SECRET` | `tomato-live-dev-secret-change-me` | HS256 signing secret |
| `ENABLE_EVAL_HOOKS` | `false` | Enables `POST /api/eval/actors` when `true` |
| `PAYMENT_WEBHOOK_SECRET` | `whsec_aiopen_r2_test` | HMAC-SHA256 secret for `X-Signature` |
| `OPENAI_API_KEY` | *(empty — deterministic fallback)* | Optional LLM key for `/api/support/ask` |
| `RIDER_OFFLINE_SECONDS` | `60` | Silence window before a rider is excluded from dispatch |
| `OFFER_TTL_SECONDS` | `30` | Dispatch offer expiration timeout |
| `DISPATCH_RADIUS_KM` | `20.0` | Search radius for nearby online riders |
| `AVG_RIDER_SPEED_KMH` | `25.0` | Average speed used for dynamic ETA calculation |

## API Endpoints

| Method | Path | Module |
| --- | --- | --- |
| `POST` | `/api/auth/register`, `/api/auth/login` | M1 Auth |
| `GET` | `/api/auth/me` | M1 Auth |
| `POST` | `/api/orders` *(requires `Idempotency-Key`)* | M2 Orders |
| `GET` | `/api/orders/{order_id}` | M2 Orders |
| `POST` | `/api/orders/{order_id}/status` | M2 State Machine |
| `GET` | `/api/orders/{order_id}/track` *(SSE)* | M5 Live Tracking |
| `POST` | `/api/riders/{rider_id}/location` | M3 Location Store |
| `GET` | `/api/riders/{rider_id}/offers` | M4 Dispatch |
| `POST` | `/api/riders/{rider_id}/offers/{offer_id}/accept` | M4 Dispatch |
| `POST` | `/api/riders/{rider_id}/offers/{offer_id}/reject` | M4 Dispatch |
| `POST` | `/api/payments/webhook` | M6 Payments |
| `POST` | `/api/support/ask` | M7 AI Support |
| `POST` | `/api/eval/actors` | Test Hook |

## Deployment (Docker / Render)

- **Docker**:
  ```bash
  docker build -t tomato-live .
  docker run -p 8000:8000 -e JWT_SECRET=prod-secret tomato-live
  ```
- **Render**: Connect the repository; Render automatically detects [render.yaml](render.yaml) to provision the web service, PostgreSQL database, and Redis instance.

See [ARCHITECTURE.md](ARCHITECTURE.md) for concurrency, timeout handling, and scaling details.
