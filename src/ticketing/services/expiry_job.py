"""Background job that marks stale pending orders as expired."""

import asyncio
import logging
from datetime import UTC, datetime

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ticketing.db.models import Order

logger = logging.getLogger(__name__)


async def expire_stale_orders(session: AsyncSession, now: datetime | None = None) -> int:
    """Mark all pending orders whose hold window has elapsed as expired."""
    cutoff = now or datetime.now(UTC)
    stmt = (
        update(Order)
        .where(Order.status == "pending", Order.hold_expires_at <= cutoff)
        .values(status="expired", updated_at=cutoff)
    )
    result = await session.execute(stmt)
    await session.commit()
    return int(result.rowcount or 0)


async def run_expiry_loop(
    session_factory: async_sessionmaker[AsyncSession],
    interval_seconds: int,
    stop_event: asyncio.Event,
) -> None:
    """Periodically expire stale pending orders until ``stop_event`` is set."""
    logger.info("Order expiry job started (interval=%ss)", interval_seconds)
    while not stop_event.is_set():
        try:
            async with session_factory() as session:
                expired_count = await expire_stale_orders(session)
            if expired_count:
                logger.info("Expired %d stale pending orders", expired_count)
        except Exception:
            logger.exception("Error while expiring stale pending orders")

        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_seconds)
        except TimeoutError:
            continue
    logger.info("Order expiry job stopped")
