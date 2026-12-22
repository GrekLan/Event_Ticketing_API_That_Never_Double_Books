# 1,000-VU k6 Benchmark Comparison

Test scenario: `bench/k6_load_test.js` — **1,000 virtual users** for **30 seconds** competing for the same **50 hot seats** (`seats 1..50`) on a single-node Docker Desktop stack (`postgres:16-alpine`, `redis:7-alpine`, `python:3.12-slim` FastAPI + Uvicorn).

Between every run, volumes were wiped (`docker compose down -v`) and re-seeded cleanly to 1 event / 2,000 seats. After every run, `bench/check_invariants.sql` verified zero duplicate active tickets and zero duplicate succeeded charges.

## Summary Table

| Metric | Run 1: Baseline (`pool=5`, Postgres before Redis) | Run 2: Pool Bump Only (`pool=30+20`, Postgres before Redis) | Run 3: Redis-First Fix (`pool=5`, Redis before Postgres + `sold` sentinel) |
| --- | ---: | ---: | ---: |
| `UVICORN_WORKERS` | `1` | `1` | `1` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `5 / 0` | `30 / 20` | `5 / 0` |
| Active tickets / Unique seats sold | `50 / 50` | `37 / 37` | `50 / 50` |
| Duplicate active tickets (SQL) | `0` | `0` | `0` |
| Duplicate charge keys (SQL) | `0` | `0` | `0` |
| Duplicate succeeded order charges (SQL) | `0` | `0` | `0` |
| Total HTTP requests | `5,263` | `4,657` | `12,854` |
| Throughput (`http_reqs`) | `154.38 req/s` | `135.26 req/s` | `416.00 req/s` |
| `hold_conflicts_409` | `5,162` | `4,400` | `12,754` |
| `hold_latency_ms` p50 | `6.18 s` | `744.56 ms` | `2.28 s` |
| `hold_latency_ms` p95 | `17.01 s` | `30.89 s` | `3.23 s` |
| `http_req_duration` p95 | `17.00 s` | `30.88 s` | `3.52 s` |
| `checkout_latency_ms` p50 | `4.03 s` | `16.19 s` | `8.97 s` |
| `checkout_latency_ms` p95 | `15.65 s` | `30.35 s` | `17.04 s` |
| `http_req_failed` (unexpected errors) | `1` (`0.01%`) | `168` (`3.60%`) | **`0` (`0.00%`)** |
| k6 threshold (`unexpected_errors==0`) | FAIL | FAIL | **PASS** |

## What Happened & Why

1. **Run 1 (Baseline):** `hold_service.py` checked PostgreSQL (`SELECT event`, `SELECT seats`, `SELECT tickets`, `INSERT order`, `INSERT order_seats`) *before* acquiring the Redis hold lock, then rolled back on `409 Conflict`. Under 1,000 VUs, losing callers saturated the 5-connection DB pool and threw 1 `QueuePool limit of size 5 overflow 0 reached` HTTP 500 error.
2. **Run 2 (Naive Pool Bump — Hypothesis Disproved):** Increasing `DB_POOL_SIZE` to `30` (`max_overflow=20`) dropped median hold latency to `744.56 ms`, **but** worsened `p95` from `17.01 s` → `30.89 s` and increased `500` errors from `1` → `168` (`QueuePool limit of size 30 overflow 20 reached`). Allowing 50 losing buyers to slam Postgres simultaneously starved the single-node database.
3. **Run 3 (Real Fix — Redis-First Fast Path):** Re-ordered `POST /events/{id}/holds` to run Redis `SET NX PX` with a provisional token *before* checking out a Postgres connection (lazy `session_factory`), promote winning holds to `order_id` via Lua compare-and-set, and replace winning holds with a `'sold'` sentinel after checkout commits. Keeping the original `DB_POOL_SIZE=5`:
   - **Throughput jumped 2.7×** (`154.38` → `416.00 req/s`, `12,854` total requests)
   - **Hold p95 latency dropped 81%** (`17.01 s` → `3.23 s`)
   - **Unexpected errors dropped to `0`** (`0.00%`)
   - **Zero double-books, zero duplicate charges** verified by `bench/check_invariants.sql`

## Why Checkout p95 Stayed at `17.04 s`

All 50 seats are claimed in the first burst and funnel into checkout simultaneously while sharing `UVICORN_WORKERS=1`, `DB_POOL_SIZE=5`, and a simulated `15 ms` payment stub latency — plus 1,000 VUs hitting the single Python event loop continuously. Scaling Uvicorn workers (`UVICORN_WORKERS=4`) or placing a virtual waiting room in front of hold creation are the natural next steps.
