-- Post-load-test SQL invariant checks.
-- Every query below MUST return 0 rows (and the DO block fails CI if violated).

DO $$
DECLARE
    dup_tickets INT;
    dup_charge_keys INT;
    dup_order_charges INT;
BEGIN
    SELECT COUNT(*) INTO dup_tickets
    FROM (
        SELECT seat_id
        FROM tickets
        WHERE status = 'active'
        GROUP BY seat_id
        HAVING COUNT(*) > 1
    ) t;

    SELECT COUNT(*) INTO dup_charge_keys
    FROM (
        SELECT idempotency_key
        FROM payment_charges
        GROUP BY idempotency_key
        HAVING COUNT(*) > 1
    ) ck;

    SELECT COUNT(*) INTO dup_order_charges
    FROM (
        SELECT order_id
        FROM payment_charges
        WHERE status = 'succeeded'
        GROUP BY order_id
        HAVING COUNT(*) > 1
    ) oc;

    RAISE NOTICE 'Invariant check -> duplicate_active_tickets=%, duplicate_charge_keys=%, duplicate_succeeded_order_charges=%',
        dup_tickets, dup_charge_keys, dup_order_charges;

    IF dup_tickets > 0 THEN
        RAISE EXCEPTION 'INVARIANT VIOLATION: % seat(s) have more than one active ticket!', dup_tickets;
    END IF;

    IF dup_charge_keys > 0 THEN
        RAISE EXCEPTION 'INVARIANT VIOLATION: % idempotency key(s) charged more than once!', dup_charge_keys;
    END IF;

    IF dup_order_charges > 0 THEN
        RAISE EXCEPTION 'INVARIANT VIOLATION: % order(s) have more than one succeeded charge!', dup_order_charges;
    END IF;
END $$;

-- Summary stats for benchmark write-up
SELECT
    COUNT(*) FILTER (WHERE status = 'active') AS active_tickets,
    COUNT(DISTINCT seat_id) FILTER (WHERE status = 'active') AS unique_seats_sold
FROM tickets;
