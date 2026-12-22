"""Domain exceptions mapped to explicit HTTP status codes."""


class TicketingError(Exception):
    """Base application error."""


class NotFoundError(TicketingError):
    """Requested resource does not exist."""


class ValidationError(TicketingError):
    """Invalid domain input."""


class SeatConflictError(TicketingError):
    """One or more requested seats are already held or sold."""

    def __init__(self, message: str, taken_seats: list[int]) -> None:
        super().__init__(message)
        self.taken_seats = taken_seats


class OrderStateError(TicketingError):
    """Order cannot transition in its current state."""


class IdempotencyPayloadMismatchError(TicketingError):
    """Idempotency-Key was reused with a different request body."""


class IdempotencyInProgressError(TicketingError):
    """An identical checkout request is currently being processed."""


class PaymentTimeoutError(TicketingError):
    """Payment provider timed out; safe to retry with the same Idempotency-Key."""


class PaymentDeclinedError(TicketingError):
    """Payment provider declined the charge."""
