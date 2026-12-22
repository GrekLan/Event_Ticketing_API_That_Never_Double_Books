"""Shared pytest fixtures for integration and concurrency tests."""

import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ticketing.config import Settings
from ticketing.db.seed import seed_database
from ticketing.db.session import create_engine, create_session_factory
from ticketing.main import create_app


def get_test_settings() -> Settings:
    return Settings(
        app_env="test",
        database_url=os.getenv(
            "TEST_DATABASE_URL",
            os.getenv(
                "DATABASE_URL",
                "postgresql+asyncpg://ticketing:ticketing@localhost:5432/ticketing",
            ),
        ),
        redis_url=os.getenv(
            "TEST_REDIS_URL",
            os.getenv("REDIS_URL", "redis://localhost:6379/0"),
        ),
        db_pool_size=20,
        db_max_overflow=10,
        expiry_job_enabled=False,
        payment_stub_mode="success",
        payment_stub_latency_ms=0,
        payment_stub_timeout_after_charge=True,
        allow_payment_fault_headers=True,
        seed_seat_count=50,
    )


@pytest_asyncio.fixture
async def test_settings() -> Settings:
    return get_test_settings()


@pytest_asyncio.fixture
async def live_services(
    test_settings: Settings,
) -> AsyncIterator[tuple[AsyncEngine, async_sessionmaker[AsyncSession], Redis, int]]:
    """Connect to live Postgres & Redis, reset tables, and seed 1 event.

    Skips cleanly if local services are not running (CI always provides both).
    """
    engine = create_engine(test_settings)
    redis = Redis.from_url(
        test_settings.redis_url, decode_responses=True, socket_connect_timeout=1.5
    )

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        await redis.ping()
    except Exception as exc:
        await redis.aclose()
        await engine.dispose()
        pytest.skip(f"Live Postgres/Redis required for this test: {exc}")

    session_factory = create_session_factory(engine)

    # Clean state before each test
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "TRUNCATE TABLE payment_charges, idempotency_keys, tickets, "
                "order_seats, orders, seats, events RESTART IDENTITY CASCADE"
            )
        )
    await redis.flushdb()

    async with session_factory() as session:
        event_id, _ = await seed_database(session)

    try:
        yield engine, session_factory, redis, event_id
    finally:
        await redis.aclose()
        await engine.dispose()


@pytest_asyncio.fixture
async def api_client(
    test_settings: Settings,
    live_services: tuple[AsyncEngine, async_sessionmaker[AsyncSession], Redis, int],
) -> AsyncIterator[tuple[AsyncClient, int, async_sessionmaker[AsyncSession], Redis]]:
    _, session_factory, redis, event_id = live_services
    app = create_app(test_settings)
    async with app.router.lifespan_context(app):
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://testserver") as client:
            yield client, event_id, session_factory, redis
