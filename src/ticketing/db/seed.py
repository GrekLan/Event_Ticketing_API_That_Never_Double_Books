"""Idempotent seed script creating 1 event with 2,000 seats."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from ticketing.config import get_settings
from ticketing.db.models import Event, Seat
from ticketing.db.session import create_engine, create_session_factory

logger = logging.getLogger(__name__)


def build_seat_rows(event_id: int, seat_count: int) -> list[dict[str, object]]:
    """Generate deterministic venue seating (sections A-D, 25 rows, 20 seats/row by default)."""
    sections = ("A", "B", "C", "D")
    seats_per_row = 20
    rows_per_section = 25

    rows: list[dict[str, object]] = []
    for section in sections:
        for row_idx in range(1, rows_per_section + 1):
            row_label = f"R{row_idx:02d}"
            for number in range(1, seats_per_row + 1):
                if len(rows) >= seat_count:
                    return rows
                rows.append(
                    {
                        "event_id": event_id,
                        "section": section,
                        "row": row_label,
                        "number": number,
                    }
                )
    return rows


async def seed_database(session: AsyncSession) -> tuple[int, int]:
    """Ensure the default event and its seats exist. Returns (event_id, seat_count)."""
    settings = get_settings()

    existing_event = await session.scalar(select(Event).order_by(Event.id).limit(1))
    if existing_event is None:
        starts_at = datetime.now(UTC) + timedelta(days=14)
        event = Event(
            name=settings.seed_event_name,
            venue=settings.seed_event_venue,
            price_cents=settings.seed_event_price_cents,
            starts_at=starts_at,
        )
        session.add(event)
        await session.flush()
        event_id = event.id
    else:
        event_id = existing_event.id

    existing_seats = await session.scalar(
        select(func.count()).select_from(Seat).where(Seat.event_id == event_id)
    )
    if existing_seats and existing_seats >= settings.seed_seat_count:
        await session.commit()
        logger.info("Database already seeded: event_id=%s seats=%s", event_id, existing_seats)
        return event_id, int(existing_seats)

    seat_rows = build_seat_rows(event_id, settings.seed_seat_count)
    if existing_seats == 0 and seat_rows:
        await session.execute(insert(Seat), seat_rows)
    await session.commit()

    final_count = await session.scalar(
        select(func.count()).select_from(Seat).where(Seat.event_id == event_id)
    )
    logger.info("Seeded database: event_id=%s seats=%s", event_id, final_count)
    return event_id, int(final_count or 0)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    settings = get_settings()
    engine = create_engine(settings)
    session_factory = create_session_factory(engine)
    try:
        async with session_factory() as session:
            await seed_database(session)
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
