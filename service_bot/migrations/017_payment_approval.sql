-- An employee may open the calendar for one specific bill revision.
-- The customer and service are derived from that bill, never from a callback.
CREATE TABLE payment_requests (
    bill_id bigint NOT NULL,
    revision integer NOT NULL,
    preview bigint NOT NULL UNIQUE REFERENCES outbox(id),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    decision text NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending','approved','denied')),
    decided_by bigint REFERENCES users(id),
    decided_at timestamptz,
    PRIMARY KEY (bill_id,revision),
    FOREIGN KEY (bill_id,revision) REFERENCES bill_versions(bill_id,version),
    CHECK ((decision='pending' AND decided_by IS NULL AND decided_at IS NULL)
        OR (decision<>'pending' AND decided_by IS NOT NULL AND decided_at IS NOT NULL))
);

CREATE VIEW payment_request_targets AS
SELECT r.preview, b.user_id, b.id, b.version, b.order_id, b.service
FROM payment_requests r
JOIN current_bills b ON (b.id,b.version)=(r.bill_id,r.revision)
JOIN outbox o ON o.id=r.preview
WHERE r.decision='pending' AND b.paid_on IS NULL
  AND b.order_state IS DISTINCT FROM 'cancelled'
  AND o.destination<0 AND o.topic IS NOT NULL AND o.sent_id IS NOT NULL;

-- Keep the existing identity, message and date checks. Even a real confirmation
-- from before the upgrade must not be usable without a new staff decision.
CREATE OR REPLACE FUNCTION promise_payment(customer bigint, target bigint, revision integer,
                                chosen date, message_ref bigint, billing_zone text)
RETURNS text LANGUAGE plpgsql VOLATILE STRICT SECURITY DEFINER SET search_path FROM CURRENT AS $$
DECLARE
    lock_key bigint;
    bill record;
    expected_action text;
BEGIN
    SELECT coalesce(order_id,-id) INTO lock_key FROM current_bills
     WHERE id=target AND user_id=customer;
    IF NOT FOUND THEN RETURN 'stale'; END IF;

    expected_action := 'psave:' || target || ':' || revision || ':' || to_char(chosen,'YYYYMMDD');
    IF NOT EXISTS (
        SELECT 1 FROM outbox o
        CROSS JOIN LATERAL jsonb_array_elements(o.keyboard::jsonb) AS k(button)
        WHERE o.destination=customer AND o.topic IS NULL AND o.sent_id=message_ref
          AND k.button->>1=expected_action
    ) THEN RETURN 'stale'; END IF;

    PERFORM pg_advisory_xact_lock(lock_key);
    SELECT * INTO bill FROM current_bills
      WHERE id=target AND user_id=customer AND version=revision
        AND order_state IS DISTINCT FROM 'cancelled' AND paid_on IS NULL;
    IF NOT FOUND OR revision>=2147483647 THEN RETURN 'stale'; END IF;
    IF NOT isfinite(chosen) OR chosen>(DATE '9999-12-31')
       OR chosen<(clock_timestamp() AT TIME ZONE billing_zone)::date THEN
        RETURN 'past';
    END IF;
    IF chosen<=bill.due_on OR NOT EXISTS (
        SELECT 1 FROM payment_requests r
        JOIN outbox confirmation ON confirmation.destination=customer
           AND confirmation.sent_id=message_ref AND confirmation.id>r.preview
        WHERE r.bill_id=target AND r.revision=$3 AND r.decision='approved'
    ) THEN RETURN 'stale'; END IF;
    IF bill.promised_on=chosen THEN RETURN 'same'; END IF;
    INSERT INTO bill_versions(bill_id,version,client_promise,due_on,promised_on,paid_on)
        VALUES (bill.id,bill.version+1,true,bill.due_on,chosen,bill.paid_on);
    RETURN 'saved';
END $$;
REVOKE ALL ON FUNCTION promise_payment(bigint,bigint,integer,date,bigint,text) FROM PUBLIC;
