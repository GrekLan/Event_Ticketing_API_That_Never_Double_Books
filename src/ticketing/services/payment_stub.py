"""Fake payment provider supporting deterministic timeouts, delays, and failures.

Like real providers (e.g. Stripe), charges are deduplicated by idempotency key so
a retry after an ambiguous network timeout returns the original charge rather
than billing the customer twice.
"""

import asyncio
import hashlib
from dataclasses import dataclass
from typing import Literal

from ticketing.services.exceptions import PaymentDeclinedError, PaymentTimeoutError

PaymentMode = Literal["success", "slow", "timeout", "fail"]


@dataclass(slots=True, frozen=True)
class ChargeResult:
    provider_charge_id: str
    amount_cents: int
    order_id: int
    idempotency_key: str
    reused_existing: bool = False


class PaymentStub:
    """In-memory idempotent payment provider stub."""

    def __init__(
        self,
        *,
        default_mode: PaymentMode = "success",
        latency_ms: int = 15,
        timeout_after_charge: bool = True,
    ) -> None:
        self._default_mode = default_mode
        self._latency_ms = latency_ms
        self._timeout_after_charge = timeout_after_charge
        self._charges: dict[str, ChargeResult] = {}
        self._charge_attempts: dict[str, int] = {}
        self._lock = asyncio.Lock()

    def _make_charge_id(self, idempotency_key: str, order_id: int) -> str:
        digest = hashlib.sha256(f"{order_id}:{idempotency_key}".encode()).hexdigest()[:16]
        return f"chg_{digest}"

    @property
    def charge_count(self) -> int:
        """Total unique succeeded charges created in the stub."""
        return len(self._charges)

    def attempts_for(self, idempotency_key: str) -> int:
        return self._charge_attempts.get(idempotency_key, 0)

    def reset(self) -> None:
        self._charges.clear()
        self._charge_attempts.clear()

    async def charge(
        self,
        *,
        order_id: int,
        amount_cents: int,
        idempotency_key: str,
        mode_override: PaymentMode | None = None,
    ) -> ChargeResult:
        mode: PaymentMode = mode_override or self._default_mode

        if mode == "slow":
            await asyncio.sleep(max(self._latency_ms / 1000.0, 0.25))
        elif self._latency_ms > 0:
            await asyncio.sleep(self._latency_ms / 1000.0)

        async with self._lock:
            self._charge_attempts[idempotency_key] = (
                self._charge_attempts.get(idempotency_key, 0) + 1
            )

            # Provider-side idempotency: if this key already charged, return it!
            existing = self._charges.get(idempotency_key)
            if existing is not None:
                return ChargeResult(
                    provider_charge_id=existing.provider_charge_id,
                    amount_cents=existing.amount_cents,
                    order_id=existing.order_id,
                    idempotency_key=existing.idempotency_key,
                    reused_existing=True,
                )

            if mode == "fail":
                raise PaymentDeclinedError("Payment was declined by the provider stub.")

            if mode == "timeout":
                if self._timeout_after_charge:
                    # Simulate the worst real-world failure: provider charged the card,
                    # then the network response timed out before reaching our API.
                    result = ChargeResult(
                        provider_charge_id=self._make_charge_id(idempotency_key, order_id),
                        amount_cents=amount_cents,
                        order_id=order_id,
                        idempotency_key=idempotency_key,
                        reused_existing=False,
                    )
                    self._charges[idempotency_key] = result
                raise PaymentTimeoutError(
                    "Payment provider timed out; retry safely with the same Idempotency-Key."
                )

            result = ChargeResult(
                provider_charge_id=self._make_charge_id(idempotency_key, order_id),
                amount_cents=amount_cents,
                order_id=order_id,
                idempotency_key=idempotency_key,
                reused_existing=False,
            )
            self._charges[idempotency_key] = result
            return result
