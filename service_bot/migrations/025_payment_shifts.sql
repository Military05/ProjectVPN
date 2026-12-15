-- A revised due date is not a receipt. Keep the two kinds of actor distinct.
ALTER TABLE bill_versions ADD COLUMN shift_staff bigint REFERENCES users,
    DROP CONSTRAINT billing_revision_actor,
    ADD CONSTRAINT billing_revision_actor CHECK (
      (shift_staff IS NULL AND (
        (NOT client_promise AND (admin_id IS NOT NULL OR
           (version=1 AND num_nonnulls(due_on,promised_on,paid_on)=0)))
        OR (client_promise AND admin_id IS NULL AND version>1
            AND paid_on IS NULL AND promised_on IS NOT NULL)))
      OR (shift_staff IS NOT NULL AND admin_id IS NULL AND NOT client_promise
          AND version>1 AND due_on IS NOT NULL AND paid_on IS NULL AND promised_on IS NULL)
    );

CREATE TABLE payment_shifts (
    bill_id bigint NOT NULL,
    revision integer NOT NULL,
    PRIMARY KEY (bill_id,revision),
    FOREIGN KEY (bill_id,revision) REFERENCES bill_versions(bill_id,version),
    extra_days integer NOT NULL CHECK (extra_days>=0),
    extra_minor bigint NOT NULL CHECK (extra_minor>=0),
    notice bigint NOT NULL UNIQUE REFERENCES outbox(id),
    CHECK (extra_days>0 OR extra_minor=0)
);

-- Preserve the OID of finance_prices so that the ledger, reports and customer
-- balance all include extensions but cash movements and tariff prices do not.
CREATE VIEW shift_totals AS
    SELECT bill_id,sum(extra_days)::integer AS days,sum(extra_minor)::bigint AS amount
    FROM payment_shifts GROUP BY bill_id;
CREATE VIEW subscription_base_prices AS
SELECT b.id, COALESCE(t.price_minor,q.amount_minor) AS expected_minor,
       CASE WHEN t.price_minor IS NOT NULL THEN t.currency ELSE q.currency END AS currency
FROM bills b
LEFT JOIN order_tariffs ot ON ot.order_id=b.order_id
LEFT JOIN tariff_versions t ON t.tariff_id=ot.tariff_id AND t.version=ot.version
LEFT JOIN LATERAL (
    SELECT amount_minor,currency FROM bill_quotes q WHERE q.bill_id=b.id
    AND NOT EXISTS (SELECT 1 FROM finance_voids v WHERE v.operation_id=q.operation_id)
    ORDER BY operation_id DESC LIMIT 1
) q ON t.price_minor IS NULL;

CREATE OR REPLACE VIEW finance_prices AS
SELECT p.id,p.expected_minor+coalesce(x.amount,0) AS expected_minor,p.currency
FROM subscription_base_prices p LEFT JOIN shift_totals x ON x.bill_id=p.id;

-- Follow the existing UTC calendar-month convention, then add whole days.
CREATE OR REPLACE VIEW order_access AS
SELECT period.*,
       state='requested' OR (expires_at IS NOT NULL AND expires_at > CURRENT_TIMESTAMP)
           AS blocks_purchase
FROM (
    SELECT o.id,o.client,o.service,o.state,o.created_at,
           CASE WHEN o.state='fulfilled' THEN
               ((o.resolved_at AT TIME ZONE 'UTC') + make_interval(months => v.duration_months)
                 + make_interval(days => coalesce(x.days,0))) AT TIME ZONE 'UTC'
           END AS expires_at
    FROM orders o
    LEFT JOIN order_tariffs ot ON ot.order_id=o.id
    LEFT JOIN tariff_versions v ON v.tariff_id=ot.tariff_id AND v.version=ot.version
    LEFT JOIN bills b ON b.order_id=o.id
    LEFT JOIN shift_totals x ON x.bill_id=b.id
    WHERE NOT o.archived
) period;

-- Deliberately omit the ledger, internal notes, payments history and admin data.
CREATE VIEW shift_open_bills AS
SELECT b.id,b.version,b.user_id,b.service,b.due_on,b.promised_on,b.currency,
       b.remaining_minor,b.expected_minor-coalesce(x.amount,0) AS base_minor,
       coalesce(x.days,0) AS previous_days,coalesce(x.amount,0) AS previous_minor,
       a.expires_at,
       ((a.expires_at AT TIME ZONE 'UTC')::date - (o.resolved_at AT TIME ZONE 'UTC')::date
         - coalesce(x.days,0)) AS period_days
FROM finance_balances b
LEFT JOIN orders o ON o.id=b.order_id
LEFT JOIN order_access a ON a.id=o.id
LEFT JOIN shift_totals x ON x.bill_id=b.id
WHERE b.paid_on IS NULL AND b.order_state IS DISTINCT FROM 'cancelled'
      AND (b.remaining_minor IS NULL OR b.remaining_minor>0);

CREATE FUNCTION preview_payment_shift(target bigint,rev integer,chosen date,extend_access boolean,zone text)
RETURNS jsonb LANGUAGE plpgsql STABLE STRICT SET search_path FROM CURRENT AS $$
DECLARE
    b record;
    delta integer;
    added bigint := 0;
    new_end timestamptz;
BEGIN
    SELECT * INTO b FROM shift_open_bills WHERE id=target AND version=rev;
    IF NOT FOUND OR rev>=2147483647 THEN RETURN '{"error":"stale"}'; END IF;
    IF b.due_on IS NULL THEN RETURN '{"error":"due"}'; END IF;
    IF b.base_minor IS NULL THEN RETURN '{"error":"price"}'; END IF;
    IF NOT isfinite(chosen) OR chosen>DATE '9999-12-31'
        OR chosen<(CURRENT_TIMESTAMP AT TIME ZONE zone)::date
        OR chosen<=b.due_on OR chosen<b.promised_on THEN
        RETURN '{"error":"date"}';
    END IF;
    delta := chosen-b.due_on;
    new_end := b.expires_at;
    IF extend_access THEN
        IF b.expires_at IS NULL OR b.period_days IS NULL OR b.period_days<=0 THEN
            RETURN '{"error":"period"}';
        END IF;
        IF b.expires_at<=CURRENT_TIMESTAMP THEN RETURN '{"error":"expired"}'; END IF;
        -- Round the cumulative amount once, including earlier paid extensions.
        added := round(b.base_minor::numeric * (b.previous_days+delta) / b.period_days)::bigint
                 - b.previous_minor;
        IF added<0 OR b.base_minor+b.previous_minor+added>9999999999 THEN
            RETURN '{"error":"limit"}';
        END IF;
        new_end := new_end + delta*interval '24 hours';
        IF (new_end AT TIME ZONE zone)::date>DATE '9999-12-31' THEN
            RETURN '{"error":"limit"}';
        END IF;
    END IF;
    RETURN jsonb_build_object('service',b.service,'old_due',b.due_on,'new_due',chosen,
        'promised_on',b.promised_on,'currency',b.currency,'days',delta,
        'extra_days',CASE WHEN extend_access THEN delta ELSE 0 END,
        'base_minor',b.base_minor,'period_days',b.period_days,'before_minor',b.remaining_minor,
        'extra_minor',added,'total_minor',b.remaining_minor+added,
        'previous_days',b.previous_days,'previous_minor',b.previous_minor,
        'expires_on',(new_end AT TIME ZONE zone)::date);
END $$;
REVOKE ALL ON FUNCTION preview_payment_shift(bigint,integer,date,boolean,text) FROM PUBLIC;

-- Exact, readable minor units, including zero and fractional currency amounts.
CREATE FUNCTION shift_amount(n bigint, c text) RETURNS text LANGUAGE sql IMMUTABLE STRICT AS $$
    SELECT (n/100)::text || CASE WHEN n%100=0 THEN '' ELSE ','||lpad((n%100)::text,2,'0') END
           || ' ' || c
$$;

CREATE FUNCTION confirm_payment_shift(target bigint,rev integer,chosen date,extend_access boolean,
                                      zone text,actor bigint,expected jsonb)
RETURNS jsonb LANGUAGE plpgsql VOLATILE STRICT SECURITY DEFINER SET search_path FROM CURRENT AS $$
DECLARE
    actual jsonb;
    owner_id bigint;
    purchase bigint;
    product text;
    msg text;
    notice_id bigint;
    via_bot boolean := session_user='svc_bot';
BEGIN
    IF via_bot THEN
        IF NOT EXISTS (SELECT 1 FROM users WHERE id=actor) THEN RETURN '{"error":"actor"}'; END IF;
    ELSIF session_user<>'svc_panel' OR NOT EXISTS (
        SELECT 1 FROM admins WHERE id=actor AND enabled
    ) THEN RETURN '{"error":"actor"}'; END IF;
    SELECT user_id,order_id INTO owner_id,purchase FROM current_bills WHERE id=target;
    IF NOT FOUND THEN RETURN '{"error":"stale"}'; END IF;
    -- Serialize extensions against new subscriptions and any concurrent payment.
    IF extend_access THEN
        PERFORM 1 FROM users WHERE id=owner_id FOR NO KEY UPDATE NOWAIT;
    END IF;
    PERFORM pg_advisory_xact_lock(coalesce(purchase,-target));
    actual := preview_payment_shift(target,rev,chosen,extend_access,zone);
    IF actual ? 'error' THEN RETURN actual; END IF;
    IF actual IS DISTINCT FROM expected THEN RETURN '{"error":"stale"}'; END IF;

    INSERT INTO bill_versions(bill_id,version,admin_id,shift_staff,due_on)
    VALUES(target,rev+1,CASE WHEN NOT via_bot THEN actor END,
           CASE WHEN via_bot THEN actor END,chosen);
    SELECT title INTO product FROM services WHERE id=actual->>'service';
    msg := product || ' · Платёж перенесён' || chr(10) ||
           'Было ' || to_char((actual->>'old_due')::date,'DD.MM.YYYY') ||
           ' → ' || to_char(chosen,'DD.MM.YYYY') || chr(10);
    IF extend_access THEN
        msg := msg || 'Остаток до переноса · ' ||
               shift_amount((actual->>'before_minor')::bigint,actual->>'currency') || chr(10) ||
               'Продление на ' || (actual->>'days') || ' дн. · +' ||
               shift_amount((actual->>'extra_minor')::bigint,actual->>'currency') || chr(10) ||
               'Доступ до ' || to_char((actual->>'expires_on')::date,'DD.MM.YYYY') || chr(10);
    ELSE
        msg := msg || 'Отсрочка без доплаты. Срок доступа не изменился.' || chr(10);
    END IF;
    msg := msg || chr(10) || 'К оплате до ' || to_char(chosen,'DD.MM.YYYY') ||
           ' · ' || shift_amount((actual->>'total_minor')::bigint,actual->>'currency');
    INSERT INTO outbox(destination,payload,keyboard,cover,notify_client,order_id)
    VALUES(owner_id,msg,jsonb_build_array(
       jsonb_build_array('Мои платежи','payments'),
       jsonb_build_array('Поддержка','support:'||(actual->>'service')),
       jsonb_build_array('Разделы','home'))::text,'home',true,purchase)
    RETURNING id INTO notice_id;
    INSERT INTO payment_shifts(bill_id,revision,extra_days,extra_minor,notice)
    VALUES(target,rev+1,(actual->>'extra_days')::integer,(actual->>'extra_minor')::bigint,notice_id);
    RETURN actual;
EXCEPTION WHEN lock_not_available THEN
    RETURN '{"error":"busy"}';
END $$;
REVOKE ALL ON FUNCTION confirm_payment_shift(bigint,integer,date,boolean,text,bigint,jsonb) FROM PUBLIC;

CREATE VIEW shift_notice_status AS
SELECT s.notice, coalesce(b.version=s.revision AND b.paid_on IS NULL AND
       b.order_state IS DISTINCT FROM 'cancelled',false) AS current_notice
FROM payment_shifts s LEFT JOIN current_bills b ON b.id=s.bill_id;

CREATE VIEW shift_history AS
SELECT s.bill_id,s.revision,s.extra_days,s.extra_minor,
       CASE WHEN o.failed IS NOT NULL THEN 'failed'
            WHEN o.sent_id IS NOT NULL OR o.retired_sent_id IS NOT NULL THEN 'sent'
            ELSE 'pending' END AS delivery
FROM payment_shifts s JOIN outbox o ON o.id=s.notice;
