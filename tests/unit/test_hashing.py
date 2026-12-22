"""Unit tests for canonical request hashing."""

import pytest

from ticketing.core.hashing import hash_request_body


@pytest.mark.unit
def test_hash_is_order_independent() -> None:
    h1 = hash_request_body({"paymentMethod": "card_tok", "email": "buyer@example.com"})
    h2 = hash_request_body({"email": "buyer@example.com", "paymentMethod": "card_tok"})
    assert h1 == h2


@pytest.mark.unit
def test_hash_differs_when_value_changes() -> None:
    h1 = hash_request_body({"email": "a@example.com"})
    h2 = hash_request_body({"email": "b@example.com"})
    assert h1 != h2


@pytest.mark.unit
def test_none_and_empty_dict_match() -> None:
    assert hash_request_body(None) == hash_request_body({})
