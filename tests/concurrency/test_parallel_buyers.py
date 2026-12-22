"""Concurrency test: 100 parallel buyers fighting over 10 seats -> zero double-books."""

import asyncio
import random
import uuid

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

pytestmark = pytest.mark.concurrency


async def test_100_parallel_buyers_zero_double_books(
    api_client: tuple[AsyncClient, int, async_sessionmaker[AsyncSession], Redis],
) -> None:
    client, event_id, session_factory, _ = api_client
    hot_seats = list(range(1, 11))
    rng = random.Random(42)

    async def buy_attempt(buyer_idx: int) -> tuple[int, int | None]:
        seat_id = rng.choice(hot_seats)
        hold_resp = await client.post(
            f"/events/{event_id}/holds",
            json={"seats": [seat_id], "buyerRef": f"buyer-{buyer_idx}"},
        )
        if hold_resp.status_code != 201:
            return hold_resp.status_code, None

        order_id = hold_resp.json()["orderId"]
        checkout_resp = await client.post(
            f"/orders/{order_id}/checkout",
            json={"email": f"buyer-{buyer_idx}@example.com"},
            headers={"Idempotency-Key": str(uuid.uuid4())},
        )
        return checkout_resp.status_code, seat_id

    results = await asyncio.gather(*(buy_attempt(i) for i in range(100)))
    paid_count = sum(1 for code, _ in results if code == 200)
    assert 1 <= paid_count <= len(hot_seats)

    async with session_factory() as session:
        duplicate_tickets = (
            await session.execute(
                text(
                    "SELECT seat_id, COUNT(*) FROM tickets "
                    "WHERE status = 'active' GROUP BY seat_id HAVING COUNT(*) > 1"
                )
            )
        ).all()
        assert duplicate_tickets == [], f"Double-booked seats found: {duplicate_tickets}"

        duplicate_charges = (
            await session.execute(
                text(
                    "SELECT order_id, COUNT(*) FROM payment_charges "
                    "WHERE status = 'succeeded' GROUP BY order_id HAVING COUNT(*) > 1"
                )
            )
        ).all()
        assert duplicate_charges == [], f"Duplicate charges found: {duplicate_charges}"
