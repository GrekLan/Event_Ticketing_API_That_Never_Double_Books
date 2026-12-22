"""Unit tests for SeatHoldStore rollback and Redis failure fallback."""

from unittest.mock import AsyncMock, MagicMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from ticketing.redis_client.holds import SeatHoldStore, hold_key


@pytest.mark.unit
async def test_partial_conflict_releases_only_acquired_seats() -> None:
    fake_redis = MagicMock()
    # Seat 1 succeeds, seat 2 fails (already held by someone else), seat 3 succeeds.
    fake_redis.set = AsyncMock(side_effect=[True, False, True])
    release_script = AsyncMock(return_value=2)
    fake_redis.register_script = MagicMock(return_value=release_script)

    store = SeatHoldStore(fake_redis)
    result = await store.acquire_holds(event_id=1, seat_ids=[3, 1, 2], order_id=99, ttl_ms=60000)

    assert result.redis_available is True
    assert result.acquired == []
    assert result.taken == [2]
    # Sorted acquisition order: 1 (ok), 2 (taken), 3 (ok) -> only 1 and 3 released via Lua.
    release_script.assert_awaited_once_with(
        keys=[hold_key(1, 1), hold_key(1, 3)],
        args=["99"],
    )


@pytest.mark.unit
async def test_redis_error_falls_back_gracefully() -> None:
    fake_redis = MagicMock()
    fake_redis.set = AsyncMock(side_effect=RedisConnectionError("Redis down"))
    fake_redis.mget = AsyncMock(side_effect=RedisConnectionError("Redis down"))
    fake_redis.register_script = MagicMock(return_value=AsyncMock(return_value=0))

    store = SeatHoldStore(fake_redis)

    acq = await store.acquire_holds(event_id=1, seat_ids=[1, 2], order_id=7, ttl_ms=60000)
    assert acq.redis_available is False
    assert acq.taken == []

    valid, available = await store.verify_holds(event_id=1, seat_ids=[1, 2], order_id=7)
    assert valid is True
    assert available is False
