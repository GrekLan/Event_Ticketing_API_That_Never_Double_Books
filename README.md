# Event Ticketing API That Never Double-Books

[![CI](https://github.com/GrekLan/Event_Ticketing_API_That_Never_Double_Books/actions/workflows/ci.yml/badge.svg)](https://github.com/GrekLan/Event_Ticketing_API_That_Never_Double_Books/actions/workflows/ci.yml)
[![Live Docs](https://img.shields.io/badge/Live_API_Docs-Swagger_UI-2563eb)](https://event-ticketing-api-that-never-double.onrender.com/docs)

A high-concurrency seat-reservation backend built with **Python, FastAPI, PostgreSQL, Redis, Docker, and GitHub Actions**. Every seat is sold once, and nobody is charged twice — even when 1,000 buyers click the same front-row seats at the same second.

- **Live API & Swagger UI:** https://event-ticketing-api-that-never-double.onrender.com/docs *(Render free tier — first request after idle may take ~30–50s to wake)*
- **Health Check:** https://event-ticketing-api-that-never-double.onrender.com/health/ready

## The problem

When a 2,000-seat venue puts a popular show on sale at 10:00 AM, thousands of buyers race for the same seats. Naive "check if free, then insert" logic fails under concurrency: two buyers both see seat A12 as available, both pay, and the venue faces refunds and angry fans at the door.

## What I built

![Architecture diagram](docs/architecture.svg)

- **FastAPI (async ASGI) API:** Exposes event/seat browsing, atomic seat holds (`POST /events/{id}/holds`), idempotent checkout (`POST /orders/{id}/checkout`), readiness probes (`/health/ready`), and interactive OpenAPI docs at `/docs`.
- **Redis fast-path holds (`src/ticketing/redis_client/holds.py`):** Uses atomic `SET hold:{event}:{seat} {orderId} NX PX 600000` (10-minute TTL, first writer wins). If any seat in a multi-seat request fails, a **Lua compare-and-delete script** rolls back only the holds owned by that `orderId`. If Redis goes down, checkout safely degrades to PostgreSQL's unique index rather than double-booking.
- **PostgreSQL source of truth (`alembic/versions/0001_initial_schema.py`):** Stores `events`, `seats`, `orders`, `order_seats`, `tickets`, `idempotency_keys`, and `payment_charges`. Two partial unique indexes make double-booking and double-charging impossible at the database layer:
  - `one_active_ticket_per_seat` on `tickets(seat_id) WHERE status = 'active'`
  - `one_succeeded_charge_per_order` on `payment_charges(order_id) WHERE status = 'succeeded'`
- **Idempotent checkout & fault-injectable payment stub (`src/ticketing/services/checkout_service.py`):** Requires an `Idempotency-Key` header, stores a canonical SHA-256 hash of the request body, replays stored responses on retries (`X-Idempotent-Replay: true`), rejects mismatched bodies with `422`, and executes ticket insertion + order completion + charge recording in a single ACID transaction. The payment stub supports deterministic `success`, `slow`, `timeout` (simulating a charge succeeded before network timeout), and `fail` modes.
- **Background order expiry job (`src/ticketing/services/expiry_job.py`):** Periodically marks stale `pending` orders whose hold window has elapsed as `expired` (indexed via `ix_orders_pending_expires_at`).

## Results

Measured with `bench/k6_load_test.js` (**1,000 virtual users**, **30 seconds**, all fighting over the same **50 hot seats** on a single-node Docker Desktop stack: `postgres:16-alpine`, `redis:7-alpine`, `python:3.12-slim` FastAPI + Uvicorn). Between runs, volumes were wiped (`docker compose down -v`) and re-seeded to 2,000 seats. Full log summary in [bench/results/comparison.md](bench/results/comparison.md).

| metric | before / baseline (`pool=5`, Postgres before Redis) | after fix (`pool=5`, Redis-first + `sold` sentinel) |
| --- | --- | --- |
| Double-booked seats (SQL check) | `0` | `0` |
| Duplicate succeeded charges (SQL check) | `0` | `0` |
| Active tickets / Unique seats sold | `50 / 50` | `50 / 50` |
| Total requests (30s) | `5,263` | `12,854` |
| Hold p50 latency | `6.18 s` | `2.28 s` |
| Hold p95 latency | `17.01 s` | `3.23 s` (**−81%**) |
| Overall HTTP p95 latency | `17.00 s` | `3.52 s` (**−79%**) |
| Checkout p50 latency | `4.03 s` | `8.97 s` |
| Checkout p95 latency | `15.65 s` | `17.04 s` |
| Error rate (excluding expected `409`) | `0.01%` (`1` `QueuePool` timeout) | **`0.00%` (`0` errors)** |
| Throughput | `154.38 req/s` | **`416.00 req/s` (2.7×)** |

**What actually broke (and the experiment that proved it):**
1. The baseline ran Postgres validation and `INSERT`/`ROLLBACK` *before* checking Redis, exhausting `DB_POOL_SIZE=5` (`QueuePool limit of size 5 overflow 0 reached`).
2. **Naive pool bump disproved:** Raising `DB_POOL_SIZE=30, DB_MAX_OVERFLOW=20` *alone* dropped median hold latency to `744.56 ms`, but spiked `p95` to `30.89 s` and HTTP 500s to `168` (`3.60%`) because 50 losing buyers hammered Postgres concurrently.
3. **Real fix:** Moving Redis `SET NX PX` hold acquisition **in front of** Postgres connection checkout (lazy DB session + Lua promote + post-sale `'sold'` sentinel) — while keeping the exact same `DB_POOL_SIZE=5` — eliminated all 500 errors, lifted throughput **2.7×**, and cut hold `p95` latency from **`17.01 s` → `3.23 s`**.

*Note on checkout tail latency:* All 50 winning orders burst into checkout at once while sharing `UVICORN_WORKERS=1`, `DB_POOL_SIZE=5`, and the `15 ms` payment stub alongside 1,000 VUs on one event loop. Scaling workers or adding a waiting room would address that next.

### How to measure & reproduce

```bash
cp .env.example .env
docker compose up -d --build --wait

# 1,000 virtual users fighting over the same 50 seats for 30s
docker compose --profile bench run --rm k6

# Verify zero double-booked seats and zero duplicate charges in Postgres
docker compose exec -T postgres psql -U ticketing -d ticketing -v ON_ERROR_STOP=1 < bench/check_invariants.sql
```

Reset state between runs with `docker compose down -v`. See [bench/results/README.md](bench/results/README.md).

## Decisions and tradeoffs

Full write-up in [docs/decisions.md](docs/decisions.md). Highlights:

- **Redis is the fast path; Postgres is the guarantee.** Redis absorbs hot-seat contention in memory, while the partial unique index prevents double-booking even if Redis restarts and loses hold keys. I accept a rare `409` on failover instead of a double-book.
- **No check-then-write.** Hold acquisition (`SET NX PX`), release (Lua compare-and-delete), and ticket issuance (single DB transaction + partial unique index) are all atomic.
- **Idempotency key + body hash on checkout.** Extra DB writes per checkout are the price for guaranteeing safe retries across ambiguous payment timeouts.
- **Python + FastAPI over Node.js + TypeScript.** Concurrency correctness lives in Redis, Postgres, and HTTP semantics rather than the API language. Strict async I/O (`asyncpg` + `redis.asyncio`) matches Node's non-blocking model while keeping OpenAPI at `/docs` built in.

## Run it

```bash
git clone https://github.com/GrekLan/Event_Ticketing_API_That_Never_Double_Books.git
cd Event_Ticketing_API_That_Never_Double_Books
cp .env.example .env
docker compose up --build
```

Then open:
- Interactive API docs: `http://localhost:8000/docs`
- Readiness probe: `http://localhost:8000/health/ready`
- Seeded event: `GET http://localhost:8000/events` (1 event, 2,000 seats)

### Local development & tests (with `uv`)

```bash
uv sync --dev
uv run ruff check src tests
uv run ruff format --check src tests
uv run pytest -m unit

# With Postgres & Redis running:
uv run alembic upgrade head
uv run pytest -m "integration or concurrency"
```

### Demo: timeout mid-checkout and safe retry

```bash
# 1. Hold seat 1
curl -s -X POST http://localhost:8000/events/1/holds \
  -H "Content-Type: application/json" \
  -d '{"seats":[1]}'

# 2. Simulate payment succeeding then timing out (returns 504)
curl -i -X POST http://localhost:8000/orders/1/checkout \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-key-1" \
  -H "X-Payment-Mode: timeout" \
  -d '{"email":"buyer@example.com"}'

# 3. Retry with the SAME Idempotency-Key (returns 200, exactly 1 charge in DB)
curl -i -X POST http://localhost:8000/orders/1/checkout \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: demo-key-1" \
  -d '{"email":"buyer@example.com"}'
```

## What's next

- Add a **transactional outbox** table for `ticket_issued` events so confirmation emails are published reliably after commit.
- Add a **virtual waiting room** (rate-limiting queue) to smooth sudden traffic spikes before they hit hold acquisition, and deploy to Fly.io / Render / Railway with a 3-minute walkthrough video.
