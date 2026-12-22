"""Unit tests for the idempotent payment provider stub."""

import pytest

from ticketing.services.exceptions import PaymentDeclinedError, PaymentTimeoutError
from ticketing.services.payment_stub import PaymentStub


@pytest.mark.unit
async def test_timeout_then_retry_creates_single_charge() -> None:
    stub = PaymentStub(default_mode="success", latency_ms=0, timeout_after_charge=True)

    with pytest.raises(PaymentTimeoutError):
        await stub.charge(
            order_id=10,
            amount_cents=7500,
            idempotency_key="idem-timeout-1",
            mode_override="timeout",
        )

    assert stub.charge_count == 1
    assert stub.attempts_for("idem-timeout-1") == 1

    retry = await stub.charge(
        order_id=10,
        amount_cents=7500,
        idempotency_key="idem-timeout-1",
        mode_override="success",
    )
    assert retry.reused_existing is True
    assert stub.charge_count == 1
    assert stub.attempts_for("idem-timeout-1") == 2


@pytest.mark.unit
async def test_declined_payment_records_no_charge() -> None:
    stub = PaymentStub(default_mode="fail", latency_ms=0)
    with pytest.raises(PaymentDeclinedError):
        await stub.charge(order_id=1, amount_cents=5000, idempotency_key="idem-fail-1")
    assert stub.charge_count == 0


@pytest.mark.unit
async def test_same_key_replays_original_charge_id() -> None:
    stub = PaymentStub(default_mode="success", latency_ms=0)
    first = await stub.charge(order_id=42, amount_cents=15000, idempotency_key="idem-ok-1")
    second = await stub.charge(order_id=42, amount_cents=15000, idempotency_key="idem-ok-1")
    assert first.provider_charge_id == second.provider_charge_id
    assert first.reused_existing is False
    assert second.reused_existing is True
    assert stub.charge_count == 1
