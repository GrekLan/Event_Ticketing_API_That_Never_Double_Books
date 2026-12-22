"""Atomic Redis seat holds with Lua compare-and-delete release."""

import logging
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

# Delete each hold key ONLY if its stored value still equals our owner token.
# Prevents a slow or retried request from deleting another buyer's hold.
RELEASE_HOLD_LUA = """
local released = 0
for i = 1, #KEYS do
    if redis.call('GET', KEYS[i]) == ARGV[1] then
        redis.call('DEL', KEYS[i])
        released = released + 1
    end
end
return released
"""

# Atomically swap a provisional hold token to the committed order ID.
PROMOTE_HOLD_LUA = """
local promoted = 0
for i = 1, #KEYS do
    if redis.call('GET', KEYS[i]) == ARGV[1] then
        redis.call('SET', KEYS[i], ARGV[2], 'PX', ARGV[3])
        promoted = promoted + 1
    end
end
return promoted
"""

# Atomically replace our active hold with a 'sold' sentinel so post-sale
# contenders bounce off Redis without opening a PostgreSQL connection.
MARK_SOLD_LUA = """
local marked = 0
for i = 1, #KEYS do
    local current = redis.call('GET', KEYS[i])
    if current == ARGV[1] or current == false then
        redis.call('SET', KEYS[i], 'sold', 'PX', ARGV[2])
        marked = marked + 1
    end
end
return marked
"""

SOLD_SENTINEL_TTL_MS = 86_400_000  # 24h cache; Postgres unique index is always the guarantee.


def hold_key(event_id: int, seat_id: int) -> str:
    return f"hold:{event_id}:{seat_id}"


@dataclass(slots=True)
class HoldAcquisitionResult:
    acquired: list[int]
    taken: list[int]
    redis_available: bool = True


class SeatHoldStore:
    """Fast-path seat hold store backed by Redis."""

    def __init__(self, redis: Redis) -> None:
        self._redis = redis
        self._release_script = redis.register_script(RELEASE_HOLD_LUA)
        self._promote_script = redis.register_script(PROMOTE_HOLD_LUA)
        self._mark_sold_script = redis.register_script(MARK_SOLD_LUA)

    async def acquire_holds(
        self,
        event_id: int,
        seat_ids: list[int],
        order_id: int | str,
        ttl_ms: int,
    ) -> HoldAcquisitionResult:
        """Atomically attempt to hold every seat using SET NX PX.

        Seats are sorted before acquisition to keep ordering deterministic.
        If any seat is already held, all seats acquired during this call are
        released via Lua before returning the conflicting seat IDs.
        """
        ordered_seats = sorted(set(seat_ids))
        owner = str(order_id)
        acquired: list[int] = []
        taken: list[int] = []

        try:
            for seat_id in ordered_seats:
                key = hold_key(event_id, seat_id)
                ok = await self._redis.set(key, owner, nx=True, px=ttl_ms)
                if ok:
                    acquired.append(seat_id)
                else:
                    taken.append(seat_id)
        except RedisError as exc:
            logger.warning(
                "Redis unavailable during hold acquisition; falling back to Postgres guarantee: %s",
                exc,
            )
            if acquired:
                await self.release_holds(event_id, acquired, owner)
            return HoldAcquisitionResult(acquired=[], taken=[], redis_available=False)

        if taken:
            await self.release_holds(event_id, acquired, owner)
            return HoldAcquisitionResult(acquired=[], taken=taken, redis_available=True)

        return HoldAcquisitionResult(acquired=acquired, taken=[], redis_available=True)

    async def promote_holds(
        self,
        event_id: int,
        seat_ids: list[int],
        old_owner: str,
        new_owner: int | str,
        ttl_ms: int,
    ) -> bool:
        """Atomically swap a provisional hold token to the final order ID."""
        if not seat_ids:
            return False
        keys = [hold_key(event_id, seat_id) for seat_id in sorted(set(seat_ids))]
        try:
            promoted = await self._promote_script(
                keys=keys,
                args=[old_owner, str(new_owner), str(ttl_ms)],
            )
            return int(promoted) == len(keys)
        except RedisError as exc:
            logger.warning("Redis unavailable during hold promotion: %s", exc)
            return False

    async def mark_sold(
        self,
        event_id: int,
        seat_ids: list[int],
        order_id: int | str,
        ttl_ms: int = SOLD_SENTINEL_TTL_MS,
    ) -> int:
        """Mark sold seats in Redis so future contenders reject without hitting Postgres."""
        if not seat_ids:
            return 0
        keys = [hold_key(event_id, seat_id) for seat_id in sorted(set(seat_ids))]
        try:
            marked = await self._mark_sold_script(
                keys=keys,
                args=[str(order_id), str(ttl_ms)],
            )
            return int(marked)
        except RedisError as exc:
            logger.warning("Redis unavailable while marking seats sold: %s", exc)
            return 0

    async def release_holds(self, event_id: int, seat_ids: list[int], order_id: int | str) -> int:
        """Delete holds owned by ``order_id`` via Lua compare-and-delete."""
        if not seat_ids:
            return 0
        keys = [hold_key(event_id, seat_id) for seat_id in sorted(set(seat_ids))]
        try:
            deleted = await self._release_script(keys=keys, args=[str(order_id)])
            return int(deleted)
        except RedisError as exc:
            logger.warning("Redis unavailable during hold release (keys expire via TTL): %s", exc)
            return 0

    async def verify_holds(
        self, event_id: int, seat_ids: list[int], order_id: int
    ) -> tuple[bool, bool]:
        """Verify all seats are still held by ``order_id``.

        Returns ``(holds_valid, redis_available)``. When Redis is unreachable,
        returns ``(True, False)`` so checkout can fall back to the Postgres
        partial unique index rather than failing closed blindly.
        """
        if not seat_ids:
            return False, True
        keys = [hold_key(event_id, seat_id) for seat_id in sorted(set(seat_ids))]
        owner = str(order_id)
        try:
            values = await self._redis.mget(keys)
        except RedisError as exc:
            logger.warning(
                "Redis unavailable during hold verification; relying on Postgres constraint: %s",
                exc,
            )
            return True, False

        return all(val == owner for val in values), True

    async def get_held_seat_ids(self, event_id: int, seat_ids: list[int]) -> set[int]:
        """Return the subset of ``seat_ids`` that currently have an active Redis hold."""
        if not seat_ids:
            return set()
        ordered = sorted(set(seat_ids))
        keys = [hold_key(event_id, seat_id) for seat_id in ordered]
        try:
            values = await self._redis.mget(keys)
        except RedisError as exc:
            logger.warning("Redis unavailable while reading held seats: %s", exc)
            return set()
        return {seat_id for seat_id, val in zip(ordered, values, strict=True) if val is not None}
