"""FastAPI application entrypoint and lifecycle management."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI

from ticketing.api.routes import events, health, orders
from ticketing.config import Settings, get_settings
from ticketing.db.session import create_engine, create_session_factory
from ticketing.redis_client.client import create_redis_client
from ticketing.redis_client.holds import SeatHoldStore
from ticketing.services.expiry_job import run_expiry_loop
from ticketing.services.payment_stub import PaymentStub


def create_app(settings: Settings | None = None) -> FastAPI:
    app_settings = settings or get_settings()
    logging.basicConfig(
        level=app_settings.log_level.upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(app_settings)
        session_factory = create_session_factory(engine)
        redis = create_redis_client(app_settings)
        hold_store = SeatHoldStore(redis)
        payment_stub = PaymentStub(
            default_mode=app_settings.payment_stub_mode,
            latency_ms=app_settings.payment_stub_latency_ms,
            timeout_after_charge=app_settings.payment_stub_timeout_after_charge,
        )

        app.state.settings = app_settings
        app.state.engine = engine
        app.state.session_factory = session_factory
        app.state.redis = redis
        app.state.hold_store = hold_store
        app.state.payment_stub = payment_stub

        stop_event = asyncio.Event()
        expiry_task: asyncio.Task[None] | None = None
        if app_settings.expiry_job_enabled:
            expiry_task = asyncio.create_task(
                run_expiry_loop(
                    session_factory,
                    app_settings.expiry_job_interval_seconds,
                    stop_event,
                )
            )

        try:
            yield
        finally:
            if expiry_task is not None:
                stop_event.set()
                with suppress(asyncio.CancelledError):
                    await expiry_task
            await redis.aclose()
            await engine.dispose()

    app = FastAPI(
        title="Event Ticketing API That Never Double-Books",
        description=(
            "High-concurrency seat-reservation API combining Redis fast-path holds "
            "(SET NX PX + Lua release), PostgreSQL partial unique index guarantees, "
            "and idempotent checkout."
        ),
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )

    @app.get("/", include_in_schema=False)
    async def root() -> dict[str, str]:
        return {
            "service": "Event Ticketing API That Never Double-Books",
            "status": "ok",
            "docs": "/docs",
            "redoc": "/redoc",
            "health": "/health/ready",
            "events": "/events",
        }

    app.include_router(health.router)
    app.include_router(events.router)
    app.include_router(orders.router)
    return app


app = create_app()
