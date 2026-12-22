"""Seat-hold service: Redis fast path FIRST, PostgreSQL only for winning holds."""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ticketing.config import Settings
from ticketing.db.models import Event, Order, OrderSeat, Seat, Ticket
from ticketing.redis_client.holds import SeatHoldStore
from ticketing.services.exceptions import NotFoundError, SeatConflictError, ValidationError

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class HoldCreated:
    order_id: int
    event_id: int
    seat_ids: list[int]
    total_cents: int
    expires_at: datetime
    hold_source: str  # "redis" or "postgres_fallback"


async def create_hold(
    session_factory: async_sessionmaker[AsyncSession],
    hold_store: SeatHoldStore,
    settings: Settings,
    *,
    event_id: int,
    seat_ids: list[int],
    buyer_ref: str | None = None,
) -> HoldCreated:
    """Acquire Redis holds BEFORE checking out a PostgreSQL connection.

    Under flash-sale contention, 99%+ of callers fail at Redis SET NX PX in
    sub-millisecond memory operations and return 409 without ever touching Postgres.
    Only winning contenders open a DB session to validate and persist the order.
    """
    unique_seats = sorted(set(seat_ids))
    if not unique_seats:
        raise ValidationError("At least one seat ID is required.")

    # Step 1 (fast path): try acquiring Redis holds BEFORE acquiring a DB connection.
    provisional_owner = f"pending:{uuid.uuid4().hex}"
    hold_result = await hold_store.acquire_holds(
        event_id=event_id,
        seat_ids=unique_seats,
        order_id=provisional_owner,
        ttl_ms=settings.hold_ttl_ms,
    )
    if hold_result.taken:
        raise SeatConflictError(
            "One or more seats are currently held or sold.",
            taken_seats=hold_result.taken,
        )

    hold_source = "redis" if hold_result.redis_available else "postgres_fallback"

    # Step 2: only winners open a Postgres session to validate & create the pending order.
    try:
        async with session_factory() as session:
            event = await session.get(Event, event_id)
            if event is None:
                raise NotFoundError(f"Event {event_id} not found.")

            valid_seat_rows = await session.scalars(
                select(Seat.id).where(Seat.event_id == event_id, Seat.id.in_(unique_seats))
            )
            found_seats = set(valid_seat_rows.all())
            missing = [sid for sid in unique_seats if sid not in found_seats]
            if missing:
                raise NotFoundError(f"Seats not found for event {event_id}: {missing}")

            sold_rows = await session.scalars(
                select(Ticket.seat_id).where(
                    Ticket.seat_id.in_(unique_seats),
                    Ticket.status == "active",
                )
            )
            sold_seats = sorted(set(sold_rows.all()))
            if sold_seats:
                if hold_result.redis_available:
                    await hold_store.mark_sold(event_id, sold_seats, provisional_owner)
                raise SeatConflictError(
                    "One or more seats are already sold.",
                    taken_seats=sold_seats,
                )

            now = datetime.now(UTC)
            expires_at = now + timedelta(milliseconds=settings.hold_ttl_ms)
            total_cents = event.price_cents * len(unique_seats)

            order = Order(
                event_id=event_id,
                buyer_ref=buyer_ref,
                status="pending",
                total_cents=total_cents,
                hold_expires_at=expires_at,
                created_at=now,
                updated_at=now,
            )
            session.add(order)
            await session.flush()

            await session.execute(
                insert(OrderSeat),
                [{"order_id": order.id, "seat_id": sid} for sid in unique_seats],
            )
            order_id = int(order.id)
            await session.commit()
    except Exception:
        if hold_result.redis_available:
            await hold_store.release_holds(event_id, unique_seats, provisional_owner)
        raise

    # Step 3: swap provisional token -> committed orderId in Redis.
    if hold_result.redis_available:
        promoted = await hold_store.promote_holds(
            event_id=event_id,
            seat_ids=unique_seats,
            old_owner=provisional_owner,
            new_owner=order_id,
            ttl_ms=settings.hold_ttl_ms,
        )
        if not promoted:
            logger.warning(
                "Could not promote provisional hold to order_id=%s; Postgres remains the guarantee",
                order_id,
            )

    return HoldCreated(
        order_id=order_id,
        event_id=event_id,
        seat_ids=unique_seats,
        total_cents=total_cents,
        expires_at=expires_at,
        hold_source=hold_source,
    )
