# Tomato Live — Architecture

## 1. High-Level Overview

```text
Clients (Customer / Restaurant / Rider / Payment Provider)
   │
   ▼
FastAPI (app/main.py)
   ├── M1 Auth & Roles (app/auth.py)
   ├── M2 Orders & State Machine (app/services/order_service.py, state_machine.py)
   ├── M3 Location Store (app/services/location_service.py) ──► Redis GEO / In-Memory Haversine
   ├── M4 Async Dispatch Worker (app/services/dispatch_service.py) ──► Redis List / asyncio.Queue
   ├── M5 Live Tracking SSE Hub (app/services/tracking_service.py) ──► text/event-stream
   ├── M6 Payment Webhook (app/services/payment_service.py) ──► HMAC-SHA256 + processed_webhooks
   └── M7 AI Support (app/services/support_service.py) ──► DB + Live Location Tool Calling
   │
   ▼
PostgreSQL (or SQLite fallback) + Redis (or in-memory lock/cache fallback)
```

Every write path is decoupled from dispatch: `POST /api/orders/{id}/status` commits `READY` and pushes `order_id` onto an async queue (`Redis RPUSH` or `asyncio.Queue`), returning immediately. The background `DispatchWorker` handles rider lookup, offer creation, and timeout re-dispatching outside the HTTP request lifecycle.

---

## 2. How Double Assignment & Over-Capacity Are Prevented

Under high concurrency, two races can occur simultaneously:
1. **Double assignment**: Two riders attempt to accept offers for the same `order_id` at the same instant.
2. **Over-capacity**: One rider with `capacity = 2` (currently at 1 active order) attempts to accept two different orders at the same instant.

Tomato Live prevents both using **layered atomic guards** in `app/services/dispatch_service.py::accept_offer`:

1. **Deterministic Ordered Locking (Deadlock-Free)**:
   Every acceptance acquires two locks in a strict global order — **order lock first, then rider lock**:
   ```text
   lock("dispatch:order:<order_id>") -> lock("dispatch:rider:<rider_id>")
   ```
   Backed by Redis distributed locks in multi-instance deployments (or per-key `threading.Lock` in single-process fallback). Because every caller acquires `order` before `rider`, circular waits cannot occur.
2. **PostgreSQL Row-Level Locking (`SELECT ... FOR UPDATE`)**:
   Inside the DB transaction on PostgreSQL, the `order_offers`, `orders`, and `actors` (rider) rows are locked with `with_for_update()` so concurrent transactions across multiple workers serialize at the database engine level.
3. **Atomic Re-Validation Before Commit**:
   Inside the critical section, the handler re-reads fresh state and verifies all invariants before mutating:
   - `offer.status == PENDING` and `offer.expires_at > now`
   - `order.status == READY` and `order.rider_id is None`
   - `COUNT(active orders for rider in READY/PICKED_UP) < rider.capacity`
4. **Single-Commit State Mutation**:
   Assigning `order.rider_id = rider_id`, marking `offer.status = ACCEPTED`, and cancelling any other pending offers for the order all commit in a single ACID transaction. Any losing concurrent request sees `order.rider_id is not None` or `active_count >= capacity` and receives **`409 Conflict`**.

---

## 3. What Happens When a Rider Accepts After Timeout

Every dispatch offer is created with `expires_at = created_at + 30s` (`OFFER_TTL_SECONDS`). Expiration is enforced both **proactively** and **lazily**:

1. **Proactive Background Timeout**:
   When `DispatchWorker` creates an offer, it schedules an async timer task (`_watch_offer_timeout`) for 30 seconds. When the timer fires, it acquires `lock("dispatch:order:<order_id>")`, checks if the offer is still `PENDING` past `expires_at`, marks it `EXPIRED`, commits, and immediately re-enqueues `order_id` so the worker offers the order to the **next nearest eligible rider** (excluding previously tried riders).
2. **Lazy Atomic Check on Late Accept (`POST /api/riders/{id}/offers/{offerId}/accept`)**:
   If a rider submits an accept request after 30 seconds — even in the narrow millisecond window before the background timer runs — `accept_offer` checks `offer.expires_at <= now` inside the order lock:
   - Marks `offer.status = EXPIRED` and commits.
   - Re-enqueues `order_id` for the next nearest rider.
   - Rejects the late request with **`409 Conflict`** (`code: "OFFER_EXPIRED"`).
   - If the background timer already expired the offer, `offer.status` is already `EXPIRED` and the request is rejected with **`409 Conflict`** (`code: "OFFER_NOT_ACTIVE"`).

In all cases, a rider can never claim an expired offer, and an order never stalls when a rider ignores or rejects an offer.

---

## 4. How Location Writes Scale

Rider GPS pings (`POST /api/riders/{id}/location`) are the highest-frequency write path in a live delivery platform (e.g., 1 ping every 3–5 seconds per active rider).

1. **Hot Path in Redis GEO (`O(log N)` writes & radius queries)**:
   - Each location update pipelines `GEOADD tomato:riders:geo <lng> <lat> <rider_id>` and `SET tomato:rider:last_seen:<rider_id> <unix_ts>` in a single Redis round-trip.
   - Radius lookups during dispatch use `GEOSEARCH ... BYRADIUS <r> km ASC WITHDIST` plus a single batched `MGET` on `last_seen` keys to filter out riders silent for `> 60s` without scanning the relational database.
2. **In-Memory Fallback for Local/Zero-Dependency Runs**:
   - When `REDIS_URL` is unset, `LocationStore` stores `{rider_id: (lat, lng, last_seen)}` behind a `threading.Lock` and runs Haversine distance calculations in memory.
3. **Scaling Further Beyond Single-Instance**:
   - **Decouple PostgreSQL from GPS pings**: At high fleet sizes (10k+ riders), drop synchronous DB writes on `/location` and keep PostgreSQL strictly for durable order state, letting Redis GEO hold ephemeral live positions (optionally flushed asynchronously in batches for analytics).
   - **Horizontal SSE Fan-Out**: Replace the in-process `TrackingHub` with Redis Pub/Sub (`PUBLISH order:track:<order_id> <json>`) so any API instance can receive a rider's location ping and push live SSE updates to customers connected to any other API instance.
   - **Geospatial Sharding**: Partition Redis GEO keys by city/geohash cell if a single Redis shard approaches CPU saturation.
