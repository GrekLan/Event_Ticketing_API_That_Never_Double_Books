# Benchmark Results

Save your raw k6 outputs and before/after summaries here:

1. **Run 1 (baseline):** Default `UVICORN_WORKERS=1`, `DB_POOL_SIZE=5`, `DB_MAX_OVERFLOW=0`.
   ```bash
   docker compose up -d --build
   docker compose --profile bench run --rm k6
   docker compose exec -T postgres psql -U ticketing -d ticketing -v ON_ERROR_STOP=1 < bench/check_invariants.sql
   ```
2. **Reset state between runs:**
   ```bash
   docker compose down -v
   ```
3. **Run 2 (after one bottleneck fix):** Change **one** variable (e.g., `DB_POOL_SIZE=20` or `UVICORN_WORKERS=4` with tuned pool math), rebuild/restart, re-run the exact same k6 command and SQL invariant check, then paste the real measured numbers into `README.md`.
