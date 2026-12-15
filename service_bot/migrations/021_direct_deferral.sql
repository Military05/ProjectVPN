-- A customer request has a unique preview. The same staff card, however,
-- may be used for different bills or for later revisions of the same bill.
-- Keep the preview on a direct grant that resolves a pending or denied request.
ALTER TABLE payment_requests
    ALTER COLUMN preview DROP NOT NULL,
    ADD COLUMN origin bigint REFERENCES outbox(id),
    ADD COLUMN calendar_entry bigint UNIQUE REFERENCES outbox(id),
    ADD CONSTRAINT payment_request_source CHECK (
        (origin IS NULL AND calendar_entry IS NULL AND preview IS NOT NULL)
        OR (origin IS NOT NULL AND calendar_entry IS NOT NULL AND decision='approved'
            AND origin<calendar_entry AND (preview IS NULL OR preview<calendar_entry))
    );

-- Direct grants must precede the delivered confirmation, even when the
-- original staff card predates several intervening bill revisions. Existing
-- customer-initiated approvals continue to use their original preview.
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
        JOIN outbox staff ON staff.id=COALESCE(r.origin,r.preview)
        JOIN outbox confirmation ON confirmation.destination=customer
           AND confirmation.sent_id=message_ref AND confirmation.topic IS NULL
           AND confirmation.id>COALESCE(r.calendar_entry,r.preview)
        WHERE r.bill_id=target AND r.revision=$3 AND r.decision='approved'
          AND r.decided_by IS NOT NULL AND staff.destination<0
          AND staff.sent_id>0 AND staff.topic IS NOT NULL
    ) THEN RETURN 'stale'; END IF;
    IF bill.promised_on=chosen THEN RETURN 'same'; END IF;
    INSERT INTO bill_versions(bill_id,version,client_promise,due_on,promised_on,paid_on)
        VALUES (bill.id,bill.version+1,true,bill.due_on,chosen,bill.paid_on);
    RETURN 'saved';
END $$;
REVOKE ALL ON FUNCTION promise_payment(bigint,bigint,integer,date,bigint,text) FROM PUBLIC;
