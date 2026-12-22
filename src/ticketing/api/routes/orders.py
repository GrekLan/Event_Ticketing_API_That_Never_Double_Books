"""Order inspection and idempotent checkout endpoints."""

from typing import cast

from fastapi import APIRouter, Depends, Header, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ticketing.api.deps import (
    get_app_settings,
    get_db_session,
    get_hold_store,
    get_payment_stub,
)
from ticketing.api.schemas import CheckoutRequest, OrderOut, TicketOut
from ticketing.config import Settings
from ticketing.db.models import Order, OrderSeat, Ticket
from ticketing.redis_client.holds import SeatHoldStore
from ticketing.services.checkout_service import checkout_order
from ticketing.services.exceptions import (
    IdempotencyInProgressError,
    IdempotencyPayloadMismatchError,
    NotFoundError,
    PaymentTimeoutError,
)
from ticketing.services.payment_stub import PaymentMode, PaymentStub

router = APIRouter(prefix="/orders", tags=["orders"])

VALID_PAYMENT_MODES = {"success", "slow", "timeout", "fail"}


@router.get("/{order_id}", response_model=OrderOut)
async def get_order(
    order_id: int,
    session: AsyncSession = Depends(get_db_session),
) -> OrderOut:
    order = await session.get(Order, order_id)
    if order is None:
        raise HTTPException(status_code=404, detail=f"Order {order_id} not found.")

    seat_rows = await session.scalars(
        select(OrderSeat.seat_id).where(OrderSeat.order_id == order_id).order_by(OrderSeat.seat_id)
    )
    ticket_rows = (
        await session.scalars(select(Ticket).where(Ticket.order_id == order_id).order_by(Ticket.id))
    ).all()

    return OrderOut(
        orderId=order.id,
        eventId=order.event_id,
        status=order.status,
        totalCents=order.total_cents,
        holdExpiresAt=order.hold_expires_at,
        seatIds=list(seat_rows.all()),
        tickets=[TicketOut(ticketId=t.id, seatId=t.seat_id, status=t.status) for t in ticket_rows],
    )


@router.post(
    "/{order_id}/checkout",
    responses={
        200: {"description": "Order paid (or replayed idempotent response)."},
        400: {"description": "Missing Idempotency-Key header."},
        402: {"description": "Payment declined."},
        404: {"description": "Order not found."},
        409: {"description": "Hold expired, seat sold, or identical request in progress."},
        422: {"description": "Idempotency-Key reused with a different request body."},
        504: {"description": "Payment provider timed out; retry with same Idempotency-Key."},
    },
)
async def checkout(
    order_id: int,
    payload: CheckoutRequest | None = None,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    x_payment_mode: str | None = Header(default=None, alias="X-Payment-Mode"),
    session: AsyncSession = Depends(get_db_session),
    hold_store: SeatHoldStore = Depends(get_hold_store),
    payment_stub: PaymentStub = Depends(get_payment_stub),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    if not idempotency_key or not idempotency_key.strip():
        raise HTTPException(
            status_code=400,
            detail="Idempotency-Key header is required for checkout.",
        )

    mode_override: PaymentMode | None = None
    if x_payment_mode and settings.allow_payment_fault_headers:
        normalized_mode = x_payment_mode.strip().lower()
        if normalized_mode not in VALID_PAYMENT_MODES:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid X-Payment-Mode '{x_payment_mode}'.",
            )
        mode_override = cast(PaymentMode, normalized_mode)

    body_dict = payload.model_dump(by_alias=True, exclude_none=True) if payload is not None else {}

    try:
        result = await checkout_order(
            session,
            hold_store,
            payment_stub,
            order_id=order_id,
            idempotency_key=idempotency_key.strip(),
            payload=body_dict,
            payment_mode_override=mode_override,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except IdempotencyPayloadMismatchError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except IdempotencyInProgressError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PaymentTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc

    headers = {"X-Idempotent-Replay": "true"} if result.replayed else {}
    return JSONResponse(status_code=result.status_code, content=result.body, headers=headers)
