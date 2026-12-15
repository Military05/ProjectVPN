-- A draft belongs to just one private staff window. No cash or notices until confirmation.
CREATE TABLE cycle_drafts (
    actor bigint PRIMARY KEY REFERENCES users,
    window_id bigint NOT NULL UNIQUE REFERENCES outbox,
    draft jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX cycle_draft_expiry ON cycle_drafts (expires_at);

-- Attribute ledger entries to the actual Telegram operator. These identities
-- cannot log into the website, even if a password reset is attempted.
ALTER TABLE admins ADD COLUMN telegram_actor bigint UNIQUE REFERENCES users,
    ADD CONSTRAINT telegram_ledger_only CHECK (telegram_actor IS NULL OR
      (NOT enabled AND password_hash='' AND username='telegram.'||telegram_actor::text));

CREATE FUNCTION cycle_actor(staff bigint) RETURNS bigint LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
DECLARE result bigint;
BEGIN
    IF session_user<>'svc_bot' THEN RAISE insufficient_privilege; END IF;
    INSERT INTO admins(username,password_hash,enabled,telegram_actor)
        VALUES ('telegram.'||staff::text,'',false,staff)
        ON CONFLICT(telegram_actor) DO NOTHING;
    SELECT id INTO STRICT result FROM admins WHERE telegram_actor=staff AND NOT enabled;
    RETURN result;
END $$;
REVOKE ALL ON FUNCTION cycle_actor(bigint) FROM PUBLIC;

CREATE VIEW open_cycle_invoices AS
SELECT b.id,b.user_id,b.service,b.version,b.remaining_minor,b.due_on,b.promised_on,
       s.cycle_on,op.day AS last_on
FROM series_bills s JOIN finance_balances b ON b.id=s.bill_id
LEFT JOIN finance_operations op ON op.id=b.last_entry_id
WHERE b.paid_on IS NULL AND b.remaining_minor>0 AND b.currency='RUB';

-- Shared by the panel and Telegram, including a recheck under the same
-- customer/service transaction lock when actually enrolling.
CREATE FUNCTION enrollment_conflict(customer_id bigint, product text, starts date, receipts jsonb)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER STRICT SET search_path FROM CURRENT AS $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM users WHERE id=customer_id) THEN RETURN 'missing'; END IF;
    IF EXISTS (SELECT 1 FROM billing_series WHERE customer=customer_id AND service=product
        AND stopped_at IS NULL) THEN RETURN 'active'; END IF;
    IF EXISTS (SELECT 1 FROM finance_balances WHERE user_id=customer_id AND service=product
        AND order_state IS DISTINCT FROM 'cancelled' AND paid_on IS NULL) THEN RETURN 'open'; END IF;
    IF EXISTS (SELECT 1 FROM billing_series s JOIN series_bills x ON x.series_id=s.id
          JOIN current_bills b ON b.id=x.bill_id
          WHERE s.customer=customer_id AND s.service=product
            AND x.cycle_on+interval '1 month'>starts) THEN RETURN 'overlap'; END IF;
    IF EXISTS (SELECT 1 FROM finance_history f JOIN bill_register b ON b.id=f.bill_id
          JOIN jsonb_to_recordset(receipts) AS p(day date,amount bigint)
            ON f.day=p.day AND f.amount_minor=p.amount
          WHERE b.user_id=customer_id AND b.service=product AND f.kind='payment'
            AND NOT f.voided AND f.currency='RUB') THEN RETURN 'duplicate'; END IF;
    RETURN 'ok';
END $$;
REVOKE ALL ON FUNCTION enrollment_conflict(bigint,text,date,jsonb) FROM PUBLIC;

-- Internal helper. No direct grants on admin identities, invoices or cash tables.
CREATE FUNCTION cycle_receipt(operator_id bigint,target bigint,rev integer,receipt_day date,
    amount bigint,full_payment boolean,deadline date,promise date,request_key uuid)
RETURNS void LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE op bigint;
BEGIN
    INSERT INTO finance_operations(request_id,request_hash,admin_id,day,note)
      VALUES(request_key,sha256(convert_to(jsonb_build_array('telegram',target,rev,receipt_day,amount)::text,'UTF8')),
             operator_id,receipt_day,'Оплата 9-го · Telegram') RETURNING id INTO op;
    INSERT INTO finance_entries(operation_id,bill_id,prior_version,kind,amount_minor)
      VALUES(op,target,rev,'payment',amount);
    INSERT INTO bill_versions(bill_id,version,admin_id,due_on,promised_on,paid_on)
      VALUES(target,rev+1,operator_id,deadline,promise,CASE WHEN full_payment THEN receipt_day END);
END $$;
REVOKE ALL ON FUNCTION cycle_receipt(bigint,bigint,integer,date,bigint,boolean,date,date,uuid) FROM PUBLIC;

CREATE FUNCTION enroll_from_bot(staff bigint,request_key uuid,customer_id bigint,product text,
    starts date,deadline date,rate bigint,total bigint,receipts jsonb,zone text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER STRICT SET search_path FROM CURRENT AS $$
DECLARE today date:=(CURRENT_TIMESTAMP AT TIME ZONE zone)::date;
    ninth date:=date_trunc('month',today)::date+8;
    status text; operator_id bigint; target bigint; op bigint; p record;
    rev integer:=1; paid bigint:=0;
BEGIN
    IF today>ninth THEN ninth:=(ninth+interval '1 month')::date; END IF;
    IF deadline<>greatest(ninth,date '2027-01-09') OR starts NOT BETWEEN date '1900-01-01' AND deadline
       OR rate NOT BETWEEN 1 AND 9999999999 OR total NOT BETWEEN rate AND 9999999999
       OR jsonb_typeof(receipts)<>'array' OR jsonb_array_length(receipts)>60
       OR EXISTS (SELECT 1 FROM jsonb_to_recordset(receipts) AS pmt(day date,amount bigint)
         GROUP BY pmt.day,pmt.amount HAVING count(*)>1 OR pmt.day IS NULL OR pmt.amount IS NULL
          OR pmt.day NOT BETWEEN date '1900-01-01' AND today OR pmt.amount NOT BETWEEN 1 AND total)
       OR (SELECT sum((value->>'amount')::bigint) FROM jsonb_array_elements(receipts))>total
       THEN RETURN 'invalid'; END IF;
    IF NOT EXISTS (SELECT 1 FROM cycle_drafts d JOIN outbox o ON o.id=d.window_id
        WHERE d.actor=staff AND d.expires_at>clock_timestamp() AND o.destination=staff
          AND o.sent_id IS NOT NULL AND o.window_started_at IS NOT NULL
          AND d.draft->'payments'=receipts AND d.draft @> jsonb_build_object(
            'step','confirm','request_id',request_key,'customer',customer_id,'service',product,
            'start_on',starts,'first_due',deadline,'monthly_minor',rate,'total',total))
        THEN RETURN 'stale'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('monthly:'||customer_id||':'||product,0));
    IF EXISTS(SELECT 1 FROM billing_series WHERE id=request_key) THEN RETURN 'stale'; END IF;
    status:=enrollment_conflict(customer_id,product,starts,receipts);
    IF status<>'ok' THEN RETURN status; END IF;
    operator_id:=cycle_actor(staff);
    INSERT INTO billing_series(id,customer,service,start_on,first_due,monthly_minor,admin_id)
      VALUES(request_key,customer_id,product,starts,deadline,rate,operator_id);
    INSERT INTO bills(manual_user,manual_service,manual_created_at,request_id)
      VALUES(customer_id,product,now(),request_key) RETURNING id INTO target;
    INSERT INTO bill_versions(bill_id,version,admin_id,due_on) VALUES(target,rev,operator_id,deadline);
    INSERT INTO finance_operations(request_id,request_hash,admin_id,day,note)
      VALUES(request_key,sha256(convert_to(jsonb_build_array(target,starts,deadline,rate,total,receipts)::text,'UTF8')),
          operator_id,today,'Переход на оплату 9-го числа') RETURNING id INTO op;
    INSERT INTO bill_quotes(operation_id,bill_id,amount_minor,currency)
      VALUES(op,target,total,'RUB');
    FOR p IN SELECT * FROM jsonb_to_recordset(receipts) AS r(day date,amount bigint) ORDER BY day
    LOOP
        paid:=paid+p.amount;
        PERFORM cycle_receipt(operator_id,target,rev,p.day,p.amount,paid=total,deadline,NULL,gen_random_uuid());
        rev:=rev+1;
    END LOOP;
    -- The existing trigger produces a single combined notice, just like the website.
    INSERT INTO series_bills(series_id,cycle_on,bill_id) VALUES(request_key,deadline,target);
    RETURN 'ok';
END $$;
REVOKE ALL ON FUNCTION enroll_from_bot(bigint,uuid,bigint,text,date,date,bigint,bigint,jsonb,text) FROM PUBLIC;

CREATE FUNCTION pay_cycle_from_bot(staff bigint,request_key uuid,target bigint,rev integer,
    receipt_day date,amount bigint,zone text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER STRICT SET search_path FROM CURRENT AS $$
DECLARE b record;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM cycle_drafts d JOIN outbox o ON o.id=d.window_id
        WHERE d.actor=staff AND d.expires_at>clock_timestamp() AND o.destination=staff
          AND o.sent_id IS NOT NULL AND o.window_started_at IS NOT NULL
          AND d.draft @> jsonb_build_object('step','pay_confirm','request_id',request_key,
            'bill',target,'version',rev,'payment',jsonb_build_object('day',receipt_day,'amount',amount)))
        THEN RETURN 'stale'; END IF;
    -- All series bills are manual bills and share the panel's negative lock key.
    PERFORM pg_advisory_xact_lock(-target);
    SELECT * INTO b FROM open_cycle_invoices WHERE id=target AND version=rev;
    IF NOT FOUND OR EXISTS (SELECT 1 FROM finance_operations WHERE request_id=request_key)
        THEN RETURN 'stale'; END IF;
    IF receipt_day NOT BETWEEN date '1900-01-01' AND (CURRENT_TIMESTAMP AT TIME ZONE zone)::date
       OR receipt_day<b.last_on OR amount NOT BETWEEN 1 AND b.remaining_minor THEN RETURN 'invalid'; END IF;
    IF EXISTS (SELECT 1 FROM finance_history WHERE bill_id=target AND kind='payment'
        AND NOT voided AND day=receipt_day AND amount_minor=amount) THEN RETURN 'duplicate'; END IF;
    PERFORM cycle_receipt(cycle_actor(staff),target,rev,receipt_day,amount,
        amount=b.remaining_minor,b.due_on,b.promised_on,request_key);
    RETURN 'ok';
END $$;
REVOKE ALL ON FUNCTION pay_cycle_from_bot(bigint,uuid,bigint,integer,date,bigint,text) FROM PUBLIC;
