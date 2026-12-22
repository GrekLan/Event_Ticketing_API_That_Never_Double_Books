"""Integration tests against real PostgreSQL and Redis."""

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from redis.asyncio import Redis
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ticketing.db.models import Order, PaymentCharge, Ticket
from ticketing.redis_client.holds import SeatHoldStore, hold_key
from ticketing.services.expiry_job import expire_stale_orders

pytestmark = pytest.mark.integration


async def test_multi_seat_hold_rolls_back_on_partial_conflict(
    api_client: tuple[AsyncClient, int, async_sessionmaker[AsyncSession], Redis],
) -> None:
    client, event_id, _, redis = api_client

    first = await client.post(f"/events/{event_id}/holds", json={"seats": [2]})
    assert first.status_code == 201

    conflict = await client.post(f"/events/{event_id}/holds", json={"seats": [1, 2, 3]})
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["takenSeats"] == [2]

    # Seats 1 and 3 must NOT remain locked after the failed all-or-nothing hold.
    assert await redis.get(hold_key(event_id, 1)) is None
    assert await redis.get(hold_key(event_id, 3)) is None
    assert await redis.get(hold_key(event_id, 2)) == str(first.json()["orderId"])


async def test_lua_release_does_not_delete_other_orders_hold(
    api_client: tuple[AsyncClient, int, async_sessionmaker[AsyncSession], Redis],
) -> None:
    _, event_id, _, redis = api_client
    store = SeatHoldStore(redis)

    await redis.set(hold_key(event_id, 5), "order-owner", nx=True, px=60_000)
    deleted = await store.release_holds(event_id, [5], order_id=999)
    assert deleted == 0
    assert await redis.get(hold_key(event_id, 5)) == "order-owner"


async def test_checkout_idempotency_replay_and_body_mismatch(
    api_client: tuple[AsyncClient, int, async_sessionmaker[AsyncSession], Redis],
) -> None:
    client, event_id, session_factory, _ = api_client

    hold = await client.post(f"/events/{event_id}/holds", json={"seats": [10]})
    assert hold.status_code == 201
    order_id = hold.json()["orderId"]

    headers = {"Idempotency-Key": "checkout-key-abc"}
    body = {"email": "buyer@example.com", "paymentMethod": "tok_visa"}

    first = await client.post(f"/orders/{order_id}/checkout", json=body, headers=headers)
    assert first.status_code == 200
    assert first.headers.get("X-Idempotent-Replay") is None

    replay = await client.post(f"/orders/{order_id}/checkout", json=body, headers=headers)
    assert replay.status_code == 200
    assert replay.headers.get("X-Idempotent-Replay") == "true"
    assert replay.json() == first.json()

    mismatch = await client.post(
        f"/orders/{order_id}/checkout",
        json={"email": "different@example.com", "paymentMethod": "tok_visa"},
        headers=headers,
    )
    assert mismatch.status_code == 422

    async with session_factory() as session:
        charges = (await session.scalars(select(PaymentCharge))).all()
        tickets = (await session.scalars(select(Ticket))).all()
        assert len(charges) == 1
        assert len(tickets) == 1


async def test_timeout_mid_checkout_then_retry_charges_once(
    api_client: tuple[AsyncClient, int, async_sessionmaker[AsyncSession], Redis],
) -> None:
    client, event_id, session_factory, _ = api_client

    hold = await client.post(f"/events/{event_id}/holds", json={"seats": [11, 12]})
    assert hold.status_code == 201
    order_id = hold.json()["orderId"]

    key = "retry-after-timeout-1"
    timed_out = await client.post(
        f"/orders/{order_id}/checkout",
        json={"email": "retry@example.com"},
        headers={"Idempotency-Key": key, "X-Payment-Mode": "timeout"},
    )
    assert timed_out.status_code == 504

    succeeded = await client.post(
        f"/orders/{order_id}/checkout",
        json={"email": "retry@example.com"},
        headers={"Idempotency-Key": key, "X-Payment-Mode": "success"},
    )
    assert succeeded.status_code == 200
    assert succeeded.json()["status"] == "paid"
    assert len(succeeded.json()["tickets"]) == 2

    async with session_factory() as session:
        charges = (await session.scalars(select(PaymentCharge))).all()
        tickets = (await session.scalars(select(Ticket))).all()
        assert len(charges) == 1
        assert len(tickets) == 2


async def test_postgres_unique_index_blocks_double_book_even_if_redis_wiped(
    api_client: tuple[AsyncClient, int, async_sessionmaker[AsyncSession], Redis],
) -> None:
    client, event_id, session_factory, redis = api_client

    hold1 = await client.post(f"/events/{event_id}/holds", json={"seats": [20]})
    assert hold1.status_code == 201
    order1_id = hold1.json()["orderId"]

    # Simulate Redis restarting and losing the hold key!
    await redis.flushdb()

    hold2 = await client.post(f"/events/{event_id}/holds", json={"seats": [20]})
    assert hold2.status_code == 201
    order2_id = hold2.json()["orderId"]

    # Both buyers now hold order records referencing seat 20; checkout #1 wins.
    # Re-create Redis hold for order 2 to bypass fast-path check and prove
    # Postgres's partial unique index is the final guarantee.
    await redis.set(hold_key(event_id, 20), str(order1_id), px=60_000)
    win = await client.post(
        f"/orders/{order1_id}/checkout",
        json={},
        headers={"Idempotency-Key": "pg-guard-1"},
    )
    assert win.status_code == 200

    await redis.set(hold_key(event_id, 20), str(order2_id), px=60_000)
    lose = await client.post(
        f"/orders/{order2_id}/checkout",
        json={},
        headers={"Idempotency-Key": "pg-guard-2"},
    )
    assert lose.status_code == 409

    async with session_factory() as session:
        duplicates = (
            await session.execute(
                text(
                    "SELECT seat_id, COUNT(*) FROM tickets "
                    "WHERE status = 'active' GROUP BY seat_id HAVING COUNT(*) > 1"
                )
            )
        ).all()
        assert duplicates == []


async def test_expiry_job_marks_stale_pending_orders_expired(
    api_client: tuple[AsyncClient, int, async_sessionmaker[AsyncSession], Redis],
) -> None:
    client, event_id, session_factory, _ = api_client

    hold = await client.post(f"/events/{event_id}/holds", json={"seats": [30]})
    assert hold.status_code == 201
    order_id = hold.json()["orderId"]

    past = datetime.now(UTC) - timedelta(minutes=1)
    async with session_factory() as session:
        await session.execute(
            update(Order).where(Order.id == order_id).values(hold_expires_at=past)
        )
        await session.commit()

        count = await expire_stale_orders(session)
        assert count == 1

        refreshed = await session.get(Order, order_id)
        assert refreshed is not None
        assert refreshed.status == "expired"
