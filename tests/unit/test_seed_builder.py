"""Unit tests for deterministic seat seeding."""

import pytest

from ticketing.db.seed import build_seat_rows


@pytest.mark.unit
def test_build_seat_rows_generates_2000_unique_seats() -> None:
    rows = build_seat_rows(event_id=1, seat_count=2000)
    assert len(rows) == 2000
    coords = {(r["event_id"], r["section"], r["row"], r["number"]) for r in rows}
    assert len(coords) == 2000
