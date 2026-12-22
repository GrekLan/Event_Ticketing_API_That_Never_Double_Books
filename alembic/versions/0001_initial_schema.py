"""Initial schema for events, seats, orders, tickets, idempotency keys, and charges.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-21
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE events (
            id          BIGSERIAL PRIMARY KEY,
            name        TEXT NOT NULL,
            venue       TEXT NOT NULL,
            price_cents INTEGER NOT NULL DEFAULT 7500,
            starts_at   TIMESTAMPTZ NOT NULL,
            created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        """
    )

    op.execute(
        """
        CREATE TABLE seats (
            id       BIGSERIAL PRIMARY KEY,
            event_id BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            section  TEXT NOT NULL,
            row      TEXT NOT NULL,
            number   INTEGER NOT NULL,
            CONSTRAINT uq_seat_location UNIQUE (event_id, section, row, number)
        );
        """
    )

    op.execute(
        """
        CREATE TABLE orders (
            id              BIGSERIAL PRIMARY KEY,
            event_id        BIGINT NOT NULL REFERENCES events(id) ON DELETE CASCADE,
            buyer_ref       TEXT,
            status          TEXT NOT NULL DEFAULT 'pending',
            total_cents     INTEGER NOT NULL,
            hold_expires_at TIMESTAMPTZ NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_orders_status CHECK (status IN ('pending', 'paid', 'expired', 'failed'))
        )
        """
    )
    op.execute(
        """
        CREATE INDEX ix_orders_pending_expires_at
            ON orders (hold_expires_at)
            WHERE status = 'pending'
        """
    )

    op.execute(
        """
        CREATE TABLE order_seats (
            order_id BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            seat_id  BIGINT NOT NULL REFERENCES seats(id) ON DELETE CASCADE,
            PRIMARY KEY (order_id, seat_id)
        )
        """
    )
    op.execute("CREATE INDEX ix_order_seats_seat_id ON order_seats (seat_id)")

    op.execute(
        """
        CREATE TABLE tickets (
            id         BIGSERIAL PRIMARY KEY,
            order_id   BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            seat_id    BIGINT NOT NULL REFERENCES seats(id) ON DELETE CASCADE,
            status     TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_tickets_status CHECK (status IN ('active', 'refunded'))
        )
        """
    )
    op.execute("CREATE INDEX ix_tickets_order_id ON tickets (order_id)")
    # One active ticket per seat, enforced by PostgreSQL itself.
    # Even if Redis loses every hold key, two buyers can never own the same seat.
    op.execute(
        """
        CREATE UNIQUE INDEX one_active_ticket_per_seat
            ON tickets (seat_id)
            WHERE status = 'active'
        """
    )

    op.execute(
        """
        CREATE TABLE idempotency_keys (
            key             TEXT PRIMARY KEY,
            order_id        BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            request_hash    TEXT NOT NULL,
            status          TEXT NOT NULL,
            response_status INTEGER,
            response_body   JSONB,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
            expires_at      TIMESTAMPTZ NOT NULL,
            CONSTRAINT ck_idempotency_keys_status
                CHECK (status IN ('in_progress', 'completed', 'failed'))
        )
        """
    )
    op.execute("CREATE INDEX ix_idempotency_keys_order_id ON idempotency_keys (order_id)")

    op.execute(
        """
        CREATE TABLE payment_charges (
            id                 BIGSERIAL PRIMARY KEY,
            order_id           BIGINT NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
            idempotency_key    TEXT NOT NULL UNIQUE,
            provider_charge_id TEXT NOT NULL UNIQUE,
            amount_cents       INTEGER NOT NULL,
            status             TEXT NOT NULL,
            created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
            CONSTRAINT ck_payment_charges_status CHECK (status IN ('succeeded', 'failed'))
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX one_succeeded_charge_per_order
            ON payment_charges (order_id)
            WHERE status = 'succeeded'
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS payment_charges;")
    op.execute("DROP TABLE IF EXISTS idempotency_keys;")
    op.execute("DROP TABLE IF EXISTS tickets;")
    op.execute("DROP TABLE IF EXISTS order_seats;")
    op.execute("DROP TABLE IF EXISTS orders;")
    op.execute("DROP TABLE IF EXISTS seats;")
    op.execute("DROP TABLE IF EXISTS events;")
