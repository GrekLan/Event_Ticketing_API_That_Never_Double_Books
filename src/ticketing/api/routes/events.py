"""Event discovery, seat availability, and seat hold endpoints."""

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ticketing.api.deps import get_app_settings, get_db_session, get_hold_store
from ticketing.api.schemas import EventOut, HoldRequest, HoldResponse, SeatOut
from ticketing.config import Settings
from ticketing.db.models import Event, Seat, Ticket
from ticketing.redis_client.holds import SeatHoldStore
from ticketing.services.exceptions import NotFoundError, SeatConflictError, ValidationError
from ticketing.services.hold_service import create_hold

router = APIRouter(prefix="/events", tags=["events"])


@router.get("", response_model=list[EventOut])
async def list_events(session: AsyncSession = Depends(get_db_session)) -> list[EventOut]:
    events = (await session.scalars(select(Event).order_by(Event.id))).all()
    if not events:
        return []

    seat_counts = dict(
        (
            await session.execute(
                select(Seat.event_id, func.count(Seat.id)).group_by(Seat.event_id)
            )
        ).all()
    )
    sold_counts = dict(
        (
            await session.execute(
                select(Seat.event_id, func.count(Ticket.id))
                .join(Ticket, Ticket.seat_id == Seat.id)
                .where(Ticket.status == "active")
                .group_by(Seat.event_id)
            )
        ).all()
    )

    return [
        EventOut(
            id=event.id,
            name=event.name,
            venue=event.venue,
            priceCents=event.price_cents,
            startsAt=event.starts_at,
            totalSeats=int(seat_counts.get(event.id, 0)),
            soldSeats=int(sold_counts.get(event.id, 0)),
        )
        for event in events
    ]


@router.get("/{event_id}/seats", response_model=list[SeatOut])
async def list_event_seats(
    event_id: int,
    section: str | None = Query(default=None, description="Optional section filter (A, B, C, D)."),
    limit: int = Query(default=200, ge=1, le=2000),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_db_session),
    hold_store: SeatHoldStore = Depends(get_hold_store),
) -> list[SeatOut]:
    event = await session.get(Event, event_id)
    if event is None:
        raise HTTPException(status_code=404, detail=f"Event {event_id} not found.")

    query = select(Seat).where(Seat.event_id == event_id)
    if section:
        query = query.where(Seat.section == section.upper())
    query = query.order_by(Seat.id).offset(offset).limit(limit)

    seats = (await session.scalars(query)).all()
    seat_ids = [seat.id for seat in seats]

    sold_rows = await session.scalars(
        select(Ticket.seat_id).where(Ticket.seat_id.in_(seat_ids), Ticket.status == "active")
    )
    sold_set = set(sold_rows.all())
    held_set = await hold_store.get_held_seat_ids(event_id, seat_ids)

    result: list[SeatOut] = []
    for seat in seats:
        if seat.id in sold_set:
            seat_status = "sold"
        elif seat.id in held_set:
            seat_status = "held"
        else:
            seat_status = "available"
        result.append(
            SeatOut(
                id=seat.id,
                section=seat.section,
                row=seat.row,
                number=seat.number,
                status=seat_status,
            )
        )
    return result


@router.post(
    "/{event_id}/holds",
    response_model=HoldResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        404: {"description": "Event or seat not found."},
        409: {"description": "One or more seats are already held or sold."},
    },
)
async def hold_seats(
    event_id: int,
    payload: HoldRequest,
    request: Request,
    hold_store: SeatHoldStore = Depends(get_hold_store),
    settings: Settings = Depends(get_app_settings),
) -> HoldResponse:
    try:
        hold = await create_hold(
            request.app.state.session_factory,
            hold_store,
            settings,
            event_id=event_id,
            seat_ids=payload.seats,
            buyer_ref=payload.buyer_ref,
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except SeatConflictError as exc:
        raise HTTPException(
            status_code=409,
            detail={"message": str(exc), "takenSeats": exc.taken_seats},
        ) from exc

    return HoldResponse(
        orderId=hold.order_id,
        eventId=hold.event_id,
        seatIds=hold.seat_ids,
        totalCents=hold.total_cents,
        expiresAt=hold.expires_at,
        holdSource=hold.hold_source,  # type: ignore[arg-type]
    )
