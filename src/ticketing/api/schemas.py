"""Pydantic v2 request and response models."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class EventOut(BaseModel):
    id: int
    name: str
    venue: str
    price_cents: int = Field(alias="priceCents")
    starts_at: datetime = Field(alias="startsAt")
    total_seats: int = Field(alias="totalSeats")
    sold_seats: int = Field(alias="soldSeats")

    model_config = {"populate_by_name": True}


class SeatOut(BaseModel):
    id: int
    section: str
    row: str
    number: int
    status: Literal["available", "held", "sold"]


class HoldRequest(BaseModel):
    seats: list[int] = Field(..., min_length=1, max_length=20, description="Seat IDs to hold.")
    buyer_ref: str | None = Field(default=None, alias="buyerRef")

    model_config = {"populate_by_name": True}


class HoldResponse(BaseModel):
    order_id: int = Field(alias="orderId")
    event_id: int = Field(alias="eventId")
    seat_ids: list[int] = Field(alias="seatIds")
    total_cents: int = Field(alias="totalCents")
    expires_at: datetime = Field(alias="expiresAt")
    hold_source: Literal["redis", "postgres_fallback"] = Field(alias="holdSource")

    model_config = {"populate_by_name": True}


class CheckoutRequest(BaseModel):
    payment_method: str | None = Field(default=None, alias="paymentMethod")
    email: str | None = None

    model_config = {"populate_by_name": True, "extra": "allow"}


class TicketOut(BaseModel):
    ticket_id: int = Field(alias="ticketId")
    seat_id: int = Field(alias="seatId")
    status: str

    model_config = {"populate_by_name": True}


class OrderOut(BaseModel):
    order_id: int = Field(alias="orderId")
    event_id: int = Field(alias="eventId")
    status: str
    total_cents: int = Field(alias="totalCents")
    hold_expires_at: datetime = Field(alias="holdExpiresAt")
    seat_ids: list[int] = Field(alias="seatIds")
    tickets: list[TicketOut]

    model_config = {"populate_by_name": True}


class HealthResponse(BaseModel):
    status: str
    postgres: str
    redis: str
