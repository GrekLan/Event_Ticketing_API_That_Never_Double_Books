# Architecture Decisions & Tradeoffs

This document records the core engineering decisions made in this project, what each choice gave up, and how the design changes at larger scale.

## 1. Redis Is the Fast Path; PostgreSQL Is the Guarantee

- **Decision:** Acquire temporary 10-minute seat holds in Redis using `SET hold:{event}:{seat} {orderId} NX PX 600000` and release them with a Lua compare-and-delete script. Back final ticket ownership with a PostgreSQL partial unique index:
  ```sql
  CREATE UNIQUE INDEX one_active_ticket_per_seat
      ON tickets (seat_id)
      WHERE status = 'active';
  ```
- **Why not Redis alone?** Redis can lose volatile hold keys on restart or failover, and network partitions can split ownership. Without a database constraint, two buyers could still purchase the same seat.
- **Why not `SELECT ... FOR UPDATE` in Postgres alone?** You *can* do that for short single-request transactions, and it avoids running Redis. However, holding row locks across a 10-minute buyer checkout window stalls connections and causes heavy lock contention on hot front-row seats under flash-sale traffic. Redis absorbs the high-frequency reject traffic (`409 Conflict`) in sub-millisecond memory operations before it ever touches Postgres write locks.
- **What we gave up:** Two data stores to keep in sync and a rare edge case where Redis loses a hold, two buyers proceed to checkout, and the second buyer receives a `409 Conflict` from Postgres's unique index instead of during hold creation.
- **Why it's worth it:** Accepting a rare `409` on Redis failover is infinitely cheaper than selling seat A12 twice.

## 2. Why Not Check-Then-Write?

- **The trap:** Reading `SELECT * FROM tickets WHERE seat_id = 12`, seeing zero rows, and inserting a ticket in a second step fails immediately under concurrency (TOCTOU race). Both requests observe "free" and both insert.
- **Our fix:** Both layers are atomic:
  - Hold acquisition uses Redis `SET ... NX PX` (single atomic command).
  - Hold release uses a Lua script checking ownership before `DEL`.
  - Checkout inserts `tickets`, `payment_charges`, marks `orders.status = 'paid'`, and finalizes `idempotency_keys` in **one** PostgreSQL transaction enforced by partial unique indexes.

## 3. Idempotent Checkout with Request-Body Hashing

- **Decision:** Require an `Idempotency-Key` header on `POST /orders/{id}/checkout`. Persist `(key, order_id, request_hash, status, response_status, response_body)` in `idempotency_keys` before calling the payment stub.
- **Semantics:**
  - Same key + same canonical body (`completed`) → replay stored response (`X-Idempotent-Replay: true`).
  - Same key + different body or order → `422 Unprocessable Entity`.
  - Same key currently running (`in_progress`) → `409 Conflict`.
  - Previous attempt timed out (`failed`) → reclaim atomically and retry using the **same** key toward the payment provider.
- **What we gave up:** Extra database round trips to claim and finalize the idempotency row on every checkout.

## 4. What Happens If Redis Goes Down?

- **Decision:** On `RedisError` during hold acquisition or verification, the API logs a warning, marks `/health/ready` as `degraded` (still `200` so traffic isn't dropped unnecessarily if Postgres is healthy), and falls back to PostgreSQL's `one_active_ticket_per_seat` partial unique index.
- **Tradeoff:** Higher write contention on Postgres during the outage and more buyers hitting `409` at checkout rather than hold time — **still zero double-books**.

## 5. What Happens If Payment Succeeds, Then the API Crashes Before Committing?

- **Mitigation implemented:** The `Idempotency-Key` is passed to the payment provider stub, which deduplicates charges by key. When the client retries with the same key, the provider returns the original charge ID (`reused_existing=True`), and our API finishes the Postgres commit with **one** charge and **one** set of tickets.
- **Production follow-up:** Add a periodic reconciliation worker that compares provider-succeeded charges against `payment_charges` / `orders` in Postgres to heal abandoned checkouts where the client never retried, or refund orphaned charges.

## 6. Python + FastAPI vs. Node.js + TypeScript

- **Decision:** Implemented in Python 3.12 + FastAPI + SQLAlchemy 2.0 async + `asyncpg` + `redis.asyncio` + Alembic.
- **Reasoning:** All concurrency guarantees live in Redis, PostgreSQL, and HTTP idempotency semantics rather than the API language. Strict end-to-end async I/O mirrors Node's non-blocking event loop, FastAPI generates OpenAPI at `/docs` natively, and choosing our strongest language speeds up debugging and interview clarity.
- **Scaling watch-out:** Keep `UVICORN_WORKERS × (DB_POOL_SIZE + DB_MAX_OVERFLOW)` safely below PostgreSQL's `max_connections` (or place PgBouncer in transaction-pooling mode in front of Postgres).

## 7. Redis-First Hold Path (Measured Optimization)

- **What we initially wrote:** `POST /events/{id}/holds` checked out a Postgres session via FastAPI `Depends`, validated the event/seats, inserted `orders` + `order_seats`, and *only then* called Redis `SET NX PX` — rolling back Postgres on `409 Conflict`.
- **Why blindly raising the DB pool failed:** Under 1,000 VUs competing for 50 seats, increasing `DB_POOL_SIZE` from `5` to `30` (`max_overflow=20`) dropped median latency from `6.18 s` to `744.56 ms` but **worsened** `p95` from `17.01 s` → `30.89 s` and increased HTTP 500 errors from `1` → `168` (`QueuePool` timeout). Allowing 50 losing buyers to execute `INSERT`/`ROLLBACK` in Postgres simultaneously created more write contention than the single-node DB could absorb.
- **Final design:** Acquire a provisional Redis hold token (`pending:{uuid}`) **before** opening a Postgres session, promote the token to the committed `order_id` with a Lua compare-and-set script, and replace sold holds with a `'sold'` sentinel (24h TTL) after checkout commits. With the original `DB_POOL_SIZE=5`, hold `p95` dropped from `17.01 s` → `3.23 s` (−81%), throughput rose from `154.38` → `416.00 req/s` (2.7×), and unexpected errors fell to `0`.

## 8. How This Changes at 50 Venues on Sale at Once

- Introduce **PgBouncer** to multiplex thousands of API connections onto a bounded Postgres pool.
- Shard/partition hot `events` and `tickets` by `event_id` (or isolate mega-events onto dedicated database/Redis instances).
- Add a **virtual waiting room / token bucket queue** at the edge so buyers enter hold creation at a controlled rate instead of hammering seat A1 simultaneously.
- Move email/fulfillment notifications into a **transactional outbox** table written in the same checkout transaction so downstream failures never roll back a paid ticket.
