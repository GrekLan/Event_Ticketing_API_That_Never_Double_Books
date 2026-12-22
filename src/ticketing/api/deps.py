"""FastAPI dependency providers."""

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from ticketing.config import Settings
from ticketing.redis_client.holds import SeatHoldStore
from ticketing.services.payment_stub import PaymentStub


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    session_factory = request.app.state.session_factory
    async with session_factory() as session:
        yield session


def get_hold_store(request: Request) -> SeatHoldStore:
    return request.app.state.hold_store


def get_payment_stub(request: Request) -> PaymentStub:
    return request.app.state.payment_stub
