"""Liveness and readiness probes."""

from fastapi import APIRouter, Request, Response, status
from sqlalchemy import text

from ticketing.api.schemas import HealthResponse

router = APIRouter(prefix="/health", tags=["health"])


@router.get("/live", response_model=HealthResponse)
async def liveness() -> HealthResponse:
    return HealthResponse(status="ok", postgres="unknown", redis="unknown")


@router.get("/ready", response_model=HealthResponse)
async def readiness(request: Request, response: Response) -> HealthResponse:
    pg_status = "ok"
    redis_status = "ok"

    try:
        async with request.app.state.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        pg_status = "error"

    try:
        pong = await request.app.state.redis.ping()
        if not pong:
            redis_status = "error"
    except Exception:
        redis_status = "degraded"

    if pg_status != "ok":
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        overall = "unhealthy"
    elif redis_status != "ok":
        # API can still prevent double-booking via Postgres unique index.
        overall = "degraded"
    else:
        overall = "ok"

    return HealthResponse(status=overall, postgres=pg_status, redis=redis_status)
