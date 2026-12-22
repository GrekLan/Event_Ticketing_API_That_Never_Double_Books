"""Idempotent checkout service backed by a single atomic Postgres transaction."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ticketing.core.hashing import hash_request_body
from ticketing.db.models import IdempotencyKey, Order, OrderSeat, PaymentCharge, Ticket
from ticketing.redis_client.holds import SeatHoldStore
from ticketing.services.exceptions import (
    IdempotencyInProgressError,
    IdempotencyPayloadMismatchError,
    NotFoundError,
    PaymentDeclinedError,
    PaymentTimeoutError,
)
from ticketing.services.payment_stub import PaymentMode, PaymentStub

logger = logging.getLogger(__name__)

IDEMPOTENCY_TTL_HOURS = 24


@dataclass(slots=True)
class CheckoutResponse:
    status_code: int
    body: dict[str, Any]
    replayed: bool = False


async def _claim_idempotency_key(
    session: AsyncSession,
    *,
    key: str,
    order_id: int,
    request_hash: str,
) -> CheckoutResponse | None:
    """Atomically claim ``key`` or return a stored response if already completed.

    Returns ``None`` when the caller now owns the ``in_progress`` lock and should
    execute checkout.
    """
    now = datetime.now(UTC)
    expires_at = now + timedelta(hours=IDEMPOTENCY_TTL_HOURS)

    insert_stmt = (
        pg_insert(IdempotencyKey)
        .values(
            key=key,
            order_id=order_id,
            request_hash=request_hash,
            status="in_progress",
            created_at=now,
            updated_at=now,
            expires_at=expires_at,
        )
        .on_conflict_do_nothing(index_elements=[IdempotencyKey.key])
        .returning(IdempotencyKey.key)
    )
    inserted_key = await session.scalar(insert_stmt)
    if inserted_key is not None:
        await session.commit()
        return None

    # Key already exists: inspect it carefully.
    existing = await session.get(IdempotencyKey, key)
    if existing is None:
        await session.rollback()
        raise IdempotencyInProgressError("Concurrent idempotency state change; retry shortly.")

    if existing.order_id != order_id or existing.request_hash != request_hash:
        await session.rollback()
        raise IdempotencyPayloadMismatchError(
            "Idempotency-Key was already used with a different request payload or order."
        )

    if existing.status == "completed":
        await session.commit()
        return CheckoutResponse(
            status_code=int(existing.response_status or 200),
            body=dict(existing.response_body or {}),
            replayed=True,
        )

    if existing.status == "in_progress":
        await session.rollback()
        raise IdempotencyInProgressError(
            "A checkout request with this Idempotency-Key is already in progress."
        )

    # Previous attempt ended in a retryable failure (e.g., payment timeout).
    reclaim_stmt = (
        update(IdempotencyKey)
        .where(
            IdempotencyKey.key == key,
            IdempotencyKey.status == "failed",
            IdempotencyKey.request_hash == request_hash,
            IdempotencyKey.order_id == order_id,
        )
        .values(status="in_progress", updated_at=now)
        .returning(IdempotencyKey.key)
    )
    reclaimed = await session.scalar(reclaim_stmt)
    if reclaimed is None:
        await session.rollback()
        raise IdempotencyInProgressError(
            "Another retry for this Idempotency-Key is already running."
        )
    await session.commit()
    return None


async def _finalize_idempotency_key(
    session: AsyncSession,
    *,
    key: str,
    status: str,
    response_status: int | None,
    response_body: dict[str, Any] | None,
) -> None:
    await session.execute(
        update(IdempotencyKey)
        .where(IdempotencyKey.key == key)
        .values(
            status=status,
            response_status=response_status,
            response_body=response_body,
            updated_at=datetime.now(UTC),
        )
    )


async def checkout_order(
    session: AsyncSession,
    hold_store: SeatHoldStore,
    payment_stub: PaymentStub,
    *,
    order_id: int,
    idempotency_key: str,
    payload: dict[str, Any],
    payment_mode_override: PaymentMode | None = None,
) -> CheckoutResponse:
    """Process an idempotent order checkout inside a single DB transaction.

    Same key + same body -> replays stored response.
    Same key + different body -> raises ``IdempotencyPayloadMismatchError`` (422).
    Seat conflict / expired hold -> rolls back cleanly and returns 409.
    """
    request_hash = hash_request_body(payload)

    replayed = await _claim_idempotency_key(
        session,
        key=idempotency_key,
        order_id=order_id,
        request_hash=request_hash,
    )
    if replayed is not None:
        return replayed

    # Load order metadata and held seat IDs.
    order = await session.get(Order, order_id)
    if order is None:
        await _finalize_idempotency_key(
            session,
            key=idempotency_key,
            status="completed",
            response_status=404,
            response_body={"detail": f"Order {order_id} not found."},
        )
        await session.commit()
        raise NotFoundError(f"Order {order_id} not found.")

    seat_rows = await session.scalars(
        select(OrderSeat.seat_id).where(OrderSeat.order_id == order_id).order_by(OrderSeat.seat_id)
    )
    seat_ids = list(seat_rows.all())
    order_event_id = int(order.event_id)
    order_total_cents = int(order.total_cents)
    order_status = str(order.status)
    order_hold_expires_at = order.hold_expires_at
    now = datetime.now(UTC)

    # Check order state & hold expiration before charging.
    if order_status != "pending":
        conflict_body = {
            "detail": f"Order {order_id} is in status '{order_status}' and cannot be checked out.",
            "orderId": order_id,
            "status": order_status,
        }
        await _finalize_idempotency_key(
            session,
            key=idempotency_key,
            status="completed",
            response_status=409,
            response_body=conflict_body,
        )
        await session.commit()
        return CheckoutResponse(status_code=409, body=conflict_body)

    if order_hold_expires_at <= now:
        order.status = "expired"
        order.updated_at = now
        conflict_body = {
            "detail": f"Hold for order {order_id} has expired.",
            "orderId": order_id,
            "status": "expired",
        }
        await _finalize_idempotency_key(
            session,
            key=idempotency_key,
            status="completed",
            response_status=409,
            response_body=conflict_body,
        )
        await session.commit()
        await hold_store.release_holds(order_event_id, seat_ids, order_id)
        return CheckoutResponse(status_code=409, body=conflict_body)

    # Verify Redis holds still belong to this order (if Redis is reachable).
    holds_valid, redis_available = await hold_store.verify_holds(order_event_id, seat_ids, order_id)
    if redis_available and not holds_valid:
        conflict_body = {
            "detail": "One or more seat holds expired or are no longer owned by this order.",
            "orderId": order_id,
        }
        await _finalize_idempotency_key(
            session,
            key=idempotency_key,
            status="completed",
            response_status=409,
            response_body=conflict_body,
        )
        await session.commit()
        return CheckoutResponse(status_code=409, body=conflict_body)

    # Charge payment stub (idempotent by idempotency_key).
    try:
        charge = await payment_stub.charge(
            order_id=order_id,
            amount_cents=order_total_cents,
            idempotency_key=idempotency_key,
            mode_override=payment_mode_override,
        )
    except PaymentTimeoutError:
        # Mark retryable so the next attempt with the same Idempotency-Key can
        # complete checkout and reuse the provider's original charge.
        await _finalize_idempotency_key(
            session,
            key=idempotency_key,
            status="failed",
            response_status=504,
            response_body={
                "detail": "Payment provider timed out. Retry with same Idempotency-Key."
            },
        )
        await session.commit()
        raise
    except PaymentDeclinedError:
        body = {
            "detail": "Payment was declined.",
            "orderId": order_id,
            "status": "failed",
        }
        order.status = "failed"
        order.updated_at = datetime.now(UTC)
        await _finalize_idempotency_key(
            session,
            key=idempotency_key,
            status="completed",
            response_status=402,
            response_body=body,
        )
        await session.commit()
        await hold_store.release_holds(order_event_id, seat_ids, order_id)
        return CheckoutResponse(status_code=402, body=body)

    # Single atomic DB transaction: lock order, insert charge + tickets, mark paid,
    # and persist the idempotency response.
    try:
        locked_order = await session.scalar(
            select(Order).where(Order.id == order_id).with_for_update()
        )
        if locked_order is None or locked_order.status != "pending":
            status_val = locked_order.status if locked_order else "missing"
            conflict_body = {
                "detail": f"Order {order_id} is no longer pending (status={status_val}).",
                "orderId": order_id,
                "status": status_val,
            }
            await _finalize_idempotency_key(
                session,
                key=idempotency_key,
                status="completed",
                response_status=409,
                response_body=conflict_body,
            )
            await session.commit()
            return CheckoutResponse(status_code=409, body=conflict_body)

        session.add(
            PaymentCharge(
                order_id=order_id,
                idempotency_key=idempotency_key,
                provider_charge_id=charge.provider_charge_id,
                amount_cents=charge.amount_cents,
                status="succeeded",
            )
        )

        ticket_rows = await session.execute(
            insert(Ticket)
            .values(
                [{"order_id": order_id, "seat_id": sid, "status": "active"} for sid in seat_ids]
            )
            .returning(Ticket.id, Ticket.seat_id)
        )
        created_tickets = [
            {"ticketId": int(row.id), "seatId": int(row.seat_id), "status": "active"}
            for row in ticket_rows.all()
        ]

        locked_order.status = "paid"
        locked_order.updated_at = datetime.now(UTC)

        response_body: dict[str, Any] = {
            "orderId": order_id,
            "eventId": order_event_id,
            "status": "paid",
            "totalCents": order_total_cents,
            "chargeId": charge.provider_charge_id,
            "tickets": created_tickets,
        }
        await _finalize_idempotency_key(
            session,
            key=idempotency_key,
            status="completed",
            response_status=200,
            response_body=response_body,
        )
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        logger.warning(
            "Database uniqueness guarantee blocked double-booking for order_id=%s: %s",
            order_id,
            exc.orig,
        )
        conflict_body = {
            "detail": "One or more seats have already been sold (blocked by database constraint).",
            "orderId": order_id,
            "status": "conflict",
        }
        await session.execute(
            update(Order)
            .where(Order.id == order_id, Order.status == "pending")
            .values(status="failed", updated_at=datetime.now(UTC))
        )
        await _finalize_idempotency_key(
            session,
            key=idempotency_key,
            status="completed",
            response_status=409,
            response_body=conflict_body,
        )
        await session.commit()
        await hold_store.release_holds(order_event_id, seat_ids, order_id)
        return CheckoutResponse(status_code=409, body=conflict_body)

    # Mark seats sold in Redis so subsequent flash-sale contenders reject in < 1 ms
    # without touching PostgreSQL (Postgres partial unique index remains the guarantee).
    await hold_store.mark_sold(order_event_id, seat_ids, order_id)
    return CheckoutResponse(status_code=200, body=response_body)
