-- A promise is a new revision. The author of a customer revision is determined
-- by the immutable owner of the bill. Do not copy the customer's Telegram ID.
ALTER TABLE bill_versions
    ADD COLUMN client_promise boolean NOT NULL DEFAULT false,
    DROP CONSTRAINT bill_versions_check,
    ADD CONSTRAINT billing_revision_actor CHECK (
        (NOT client_promise AND (admin_id IS NOT NULL OR
            (version=1 AND num_nonnulls(due_on,promised_on,paid_on)=0)))
        OR
        (client_promise AND admin_id IS NULL AND version>1
            AND paid_on IS NULL AND promised_on IS NOT NULL)
    );

-- The bot can fetch open obligations for one customer. No ledger, costs,
-- operator notes, admin identity, or payment history are exposed.
CREATE FUNCTION customer_payments(customer bigint, target bigint DEFAULT NULL, purchase bigint DEFAULT NULL)
RETURNS TABLE (
    id bigint, version integer, user_id bigint, service text, order_id bigint,
    due_on date, promised_on date, remaining_minor bigint, currency text
)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path FROM CURRENT AS $$
    SELECT b.id,b.version,b.user_id,b.service,b.order_id,b.due_on,b.promised_on,
           b.remaining_minor,b.currency
    FROM finance_balances b
    WHERE b.user_id=customer AND b.paid_on IS NULL
      AND b.order_state IS DISTINCT FROM 'cancelled'
      AND (target IS NULL OR b.id=target)
      AND (purchase IS NULL OR b.order_id=purchase)
$$;
REVOKE ALL ON FUNCTION customer_payments(bigint,bigint,bigint) FROM PUBLIC;

-- Only the delivered private confirmation for this revision may set a promise.
-- Serialize with finance, date changes and order cancellation, then re-read.
CREATE FUNCTION promise_payment(customer bigint, target bigint, revision integer,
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
    IF bill.promised_on=chosen THEN RETURN 'same'; END IF;
    INSERT INTO bill_versions(bill_id,version,client_promise,due_on,promised_on,paid_on)
        VALUES (bill.id,bill.version+1,true,bill.due_on,chosen,bill.paid_on);
    RETURN 'saved';
END $$;
REVOKE ALL ON FUNCTION promise_payment(bigint,bigint,integer,date,bigint,text) FROM PUBLIC;
