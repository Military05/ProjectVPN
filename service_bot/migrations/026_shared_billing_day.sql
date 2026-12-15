-- A customer explicitly joins a monthly series. A postponement never moves
-- the series anchor. Billing dates and actual cash remain separate.
CREATE TABLE billing_series (
    id uuid PRIMARY KEY,
    customer bigint NOT NULL REFERENCES users,
    service text NOT NULL REFERENCES services,
    start_on date NOT NULL,
    first_due date NOT NULL CHECK (first_due>=DATE '2027-01-09' AND extract(day FROM first_due)=9),
    monthly_minor bigint NOT NULL CHECK (monthly_minor BETWEEN 1 AND 9999999999),
    admin_id bigint NOT NULL REFERENCES admins,
    stopped_at timestamptz,
    CHECK (start_on<=first_due)
);
CREATE UNIQUE INDEX one_live_series ON billing_series(customer,service) WHERE stopped_at IS NULL;
CREATE TABLE series_bills (
    series_id uuid NOT NULL REFERENCES billing_series,
    cycle_on date NOT NULL CHECK (extract(day FROM cycle_on)=9),
    bill_id bigint NOT NULL UNIQUE REFERENCES bills,
    PRIMARY KEY (series_id,cycle_on)
);

-- Rows in this table are snapshots of a specific amount and revision.
CREATE TABLE installment_requests (
    bill_id bigint PRIMARY KEY,
    revision integer NOT NULL,
    FOREIGN KEY (bill_id,revision) REFERENCES bill_versions(bill_id,version),
    preview bigint NOT NULL UNIQUE REFERENCES outbox,
    requested_at timestamptz NOT NULL DEFAULT now(),
    decision text NOT NULL DEFAULT 'pending' CHECK (decision IN ('pending','approved','denied')),
    decided_at timestamptz,
    admin_id bigint REFERENCES admins,
    staff_id bigint REFERENCES users,
    CHECK ((decision='pending' AND num_nonnulls(decided_at,admin_id,staff_id)=0)
        OR (decision<>'pending' AND decided_at IS NOT NULL AND num_nonnulls(admin_id,staff_id)=1))
);
CREATE TABLE installment_parts (
    bill_id bigint REFERENCES installment_requests,
    part integer NOT NULL CHECK (part BETWEEN 1 AND 12),
    due_on date NOT NULL,
    amount_minor bigint NOT NULL CHECK(amount_minor BETWEEN 1 AND 9999999999),
    PRIMARY KEY (bill_id,part),
    UNIQUE (bill_id,due_on)
);
CREATE TABLE installment_drafts (
    actor bigint PRIMARY KEY REFERENCES users,
    bill_id bigint NOT NULL REFERENCES installment_requests,
    version integer NOT NULL,
    parts jsonb NOT NULL,
    expires_at timestamptz NOT NULL
);

-- Paying down the earliest parts first is equivalent to filling the remaining
-- debt from the last part backwards. Refunds re-open the corresponding parts.
CREATE VIEW installment_balances AS
WITH base AS (
    SELECT p.*, b.remaining_minor, b.currency,
        coalesce(sum(p.amount_minor) OVER (PARTITION BY p.bill_id ORDER BY p.part
            ROWS BETWEEN 1 FOLLOWING AND UNBOUNDED FOLLOWING),0)::bigint AS later
    FROM installment_parts p JOIN finance_balances b ON b.id=p.bill_id
    WHERE b.order_state IS DISTINCT FROM 'cancelled'
)
SELECT bill_id,part,due_on,amount_minor,currency,
    CASE WHEN part=1 THEN greatest(remaining_minor-later,0)
         ELSE least(amount_minor,greatest(remaining_minor-later,0)) END AS outstanding
FROM base;

CREATE VIEW installment_status AS
SELECT r.bill_id,r.decision,r.requested_at,r.revision,
       (SELECT jsonb_agg(jsonb_build_object('part',p.part,'due_on',p.due_on,
          'amount_minor',p.amount_minor,'remaining_minor',p.outstanding)
          ORDER BY p.part) FROM installment_balances p WHERE p.bill_id=r.bill_id) AS parts
FROM installment_requests r;

CREATE VIEW collection_dates AS
SELECT b.id AS bill_id,b.user_id,greatest(b.due_on,b.promised_on) AS deadline,
       b.remaining_minor AS amount_minor,NULL::integer AS part
FROM finance_balances b
WHERE b.paid_on IS NULL AND b.order_state IS DISTINCT FROM 'cancelled'
    AND (b.remaining_minor IS NULL OR b.remaining_minor>0)
    AND (b.due_on IS NOT NULL OR b.promised_on IS NOT NULL)
    AND NOT EXISTS (SELECT 1 FROM installment_parts p WHERE p.bill_id=b.id)
UNION ALL
SELECT b.id,b.user_id,p.due_on,p.outstanding,p.part
FROM installment_balances p JOIN finance_balances b ON b.id=p.bill_id
WHERE b.paid_on IS NULL AND p.outstanding>0;
CREATE OR REPLACE VIEW payment_reminder_targets AS SELECT user_id,deadline FROM collection_dates;

CREATE TABLE billing_notices (
    entry bigint PRIMARY KEY REFERENCES outbox,
    bill_id bigint NOT NULL,
    revision integer NOT NULL,
    FOREIGN KEY (bill_id,revision) REFERENCES bill_versions(bill_id,version)
);
CREATE OR REPLACE VIEW shift_notice_status AS
SELECT s.notice, coalesce(b.version=s.revision AND b.paid_on IS NULL AND
       b.order_state IS DISTINCT FROM 'cancelled',false) AS current_notice
FROM payment_shifts s LEFT JOIN current_bills b ON b.id=s.bill_id
UNION ALL
SELECT s.entry, coalesce(b.version=s.revision AND b.order_state IS DISTINCT FROM 'cancelled',false)
FROM billing_notices s LEFT JOIN current_bills b ON b.id=s.bill_id;

CREATE FUNCTION billing_notice(target bigint, body text) RETURNS void
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
DECLARE b record; msg bigint;
BEGIN
    SELECT * INTO STRICT b FROM current_bills WHERE id=target;
    INSERT INTO outbox(destination,payload,keyboard,cover,notify_client)
    VALUES(b.user_id,replace(body,' RUB',' ₽'),jsonb_build_array(jsonb_build_array('Мои платежи','payments'),
        jsonb_build_array('Поддержка','support:'||b.service),jsonb_build_array('Разделы','home'))::text,
        'home',true) RETURNING id INTO msg;
    INSERT INTO billing_notices VALUES(msg,b.id,b.version);
END $$;
REVOKE ALL ON FUNCTION billing_notice(bigint,text) FROM PUBLIC;

-- Pin the price for every cycle. The first invoice is created through the
-- panel with its historical receipts. Only that one triggers a welcome notice.
CREATE FUNCTION announce_series() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT AS $$
DECLARE s record; b record; title text; body text;
BEGIN
    SELECT * INTO STRICT s FROM billing_series WHERE id=NEW.series_id;
    SELECT * INTO STRICT b FROM finance_balances WHERE id=NEW.bill_id;
    IF b.user_id<>s.customer OR b.service<>s.service OR b.due_on IS DISTINCT FROM NEW.cycle_on
        OR b.currency IS DISTINCT FROM 'RUB' OR b.expected_minor IS NULL THEN
        RAISE EXCEPTION 'Invalid cycle' USING ERRCODE='23514';
    END IF;
    IF NEW.cycle_on<>s.first_due THEN RETURN NEW; END IF;
    SELECT v.title INTO title FROM services v WHERE v.id=s.service;
    body := title || ' · Переход на оплату 9-го числа' || chr(10) ||
        'С ' || to_char(s.start_on,'DD.MM.YYYY') || ' до ' || to_char(s.first_due,'DD.MM.YYYY') ||
        ' · ' || shift_amount(b.expected_minor-s.monthly_minor,'RUB') || chr(10) ||
        'Учтено платежей · ' || shift_amount(b.payments,'RUB') || chr(10) ||
        CASE WHEN b.remaining_minor>=s.monthly_minor THEN 'Остаток до перехода · '
             ELSE 'Аванс на новый месяц · ' END || shift_amount(abs(b.remaining_minor-s.monthly_minor),'RUB') || chr(10) ||
        'Месяц с ' || to_char(s.first_due,'DD.MM.YYYY') || ' до ' ||
        to_char(s.first_due+interval '1 month','DD.MM.YYYY') || ' · ' ||
        shift_amount(s.monthly_minor,'RUB') || chr(10) || chr(10) ||
        'К оплате до ' || to_char(s.first_due,'DD.MM.YYYY') || ' · ' ||
        shift_amount(b.remaining_minor,'RUB') || chr(10) ||
        'Дальше оплата 9-го числа каждого месяца.';
    PERFORM billing_notice(b.id,body);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION announce_series() FROM PUBLIC;
CREATE TRIGGER series_announcement AFTER INSERT ON series_bills FOR EACH ROW EXECUTE FUNCTION announce_series();

-- Run in the bot, including when the web panel is closed. Never accept a
-- caller-supplied amount, customer or target month. Old cycles are not shifted.
CREATE FUNCTION issue_monthly_bills(zone text) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER STRICT SET search_path FROM CURRENT AS $$
DECLARE s record; next_due date; bill bigint; op bigint; n integer:=0;
    day_now date:=(CURRENT_TIMESTAMP AT TIME ZONE zone)::date;
BEGIN
    FOR s IN SELECT b.* FROM billing_series b WHERE b.stopped_at IS NULL
        AND EXISTS(SELECT 1 FROM series_bills x WHERE x.series_id=b.id)
        AND (SELECT max(x.cycle_on) FROM series_bills x WHERE x.series_id=b.id)
            + interval '1 month' <= day_now+3
        ORDER BY b.id LIMIT 40 FOR UPDATE SKIP LOCKED
    LOOP
        SELECT (max(cycle_on)+interval '1 month')::date INTO next_due
            FROM series_bills WHERE series_id=s.id;
        IF next_due>day_now+3 THEN CONTINUE; END IF;
        INSERT INTO bills(manual_user,manual_service,manual_created_at,request_id)
            VALUES(s.customer,s.service,now(),gen_random_uuid()) RETURNING id INTO bill;
        INSERT INTO bill_versions(bill_id,version,admin_id,due_on)
            VALUES(bill,1,s.admin_id,next_due);
        INSERT INTO finance_operations(request_id,request_hash,admin_id,day,note)
            VALUES(gen_random_uuid(),sha256(convert_to(s.id::text||next_due::text,'UTF8')),
            s.admin_id,day_now,'Ежемесячное начисление на 9-е число') RETURNING id INTO op;
        INSERT INTO bill_quotes(operation_id,bill_id,amount_minor,currency)
            VALUES(op,bill,s.monthly_minor,'RUB');
        INSERT INTO series_bills VALUES(s.id,next_due,bill);
        n:=n+1;
    END LOOP;
    RETURN n;
END $$;
REVOKE ALL ON FUNCTION issue_monthly_bills(text) FROM PUBLIC;

CREATE FUNCTION decide_installments(target bigint,rev integer,actor bigint,terms jsonb,zone text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER STRICT SET search_path FROM CURRENT AS $$
DECLARE b record; req record; p record; total bigint:=0; previous date;
    day_now date:=(CURRENT_TIMESTAMP AT TIME ZONE zone)::date;
    body text; title text; accepted boolean; via_bot boolean:=session_user='svc_bot';
BEGIN
    IF session_user NOT IN ('svc_bot','svc_panel') THEN RETURN 'stale'; END IF;
    IF NOT via_bot AND NOT EXISTS (SELECT 1 FROM admins WHERE id=actor AND enabled)
       THEN RETURN 'stale'; END IF;
    PERFORM pg_advisory_xact_lock(coalesce(order_id,-id)) FROM current_bills WHERE id=target;
    SELECT * INTO b FROM finance_balances WHERE id=target AND version=rev
      AND paid_on IS NULL AND order_state IS DISTINCT FROM 'cancelled' AND remaining_minor>0;
    IF NOT FOUND THEN RETURN 'stale'; END IF;
    SELECT * INTO req FROM installment_requests WHERE bill_id=target AND decision='pending' FOR UPDATE;
    IF NOT FOUND THEN RETURN 'stale'; END IF;
    IF jsonb_typeof(terms)<>'array' OR jsonb_array_length(terms)>12 THEN RETURN 'invalid'; END IF;
    accepted:=jsonb_array_length(terms)>0;
    SELECT v.title INTO title FROM services v WHERE v.id=b.service;
    body:=title || ' · ' || CASE WHEN accepted THEN 'Рассрочка одобрена' ELSE 'Заявка на рассрочку отклонена' END;
    IF accepted THEN
        IF jsonb_array_length(terms)<2 THEN RETURN 'invalid'; END IF;
        FOR p IN SELECT (value->>'day')::date AS d,(value->>'amount')::bigint AS amt
            FROM jsonb_array_elements(terms)
        LOOP
            IF p.d IS NULL OR p.amt IS NULL OR p.d<day_now OR p.d>DATE '9999-12-31'
                OR p.d<=previous OR p.amt<1 OR p.amt>b.remaining_minor THEN RETURN 'invalid'; END IF;
            previous:=p.d;
            total:=total+p.amt;
            body:=body||chr(10)||to_char(p.d,'DD.MM.YYYY')||' · '||shift_amount(p.amt,b.currency);
        END LOOP;
        IF total<>b.remaining_minor THEN RETURN 'amount'; END IF;
        INSERT INTO installment_parts(bill_id,part,due_on,amount_minor)
            SELECT target,ordinality,(value->>'day')::date,(value->>'amount')::bigint
            FROM jsonb_array_elements(terms) WITH ORDINALITY;
    END IF;
    UPDATE installment_requests SET decision=CASE WHEN accepted THEN 'approved' ELSE 'denied' END,
        decided_at=now(), admin_id=CASE WHEN NOT via_bot THEN actor END,
        staff_id=CASE WHEN via_bot THEN actor END WHERE bill_id=target;
    INSERT INTO staff_cleanup(entry) VALUES(req.preview) ON CONFLICT DO NOTHING;
    body:=body||chr(10)||'Остаток · '||shift_amount(b.remaining_minor,b.currency);
    IF EXISTS (SELECT 1 FROM series_bills WHERE bill_id=target) THEN
        body:=body||chr(10)||'Следующий месяц по-прежнему оплачивается 9-го числа.';
    END IF;
    PERFORM billing_notice(target,body);
    RETURN 'saved';
END $$;
REVOKE ALL ON FUNCTION decide_installments(bigint,integer,bigint,jsonb,text) FROM PUBLIC;

CREATE VIEW billing_lock_keys AS SELECT id,coalesce(order_id,-id) AS lock_key FROM current_bills;

-- Stop issuing new bills when the last one is deleted. Restoring an old bill
-- must never re-enable recurring billing silently.
CREATE FUNCTION close_billing_work() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT AS $$
BEGIN
    IF NEW.visibility_action='delete' THEN
        UPDATE billing_series s SET stopped_at=now()
        WHERE stopped_at IS NULL AND (SELECT bill_id FROM series_bills x
            WHERE x.series_id=s.id ORDER BY cycle_on DESC LIMIT 1)=NEW.bill_id;
    END IF;
    IF NEW.visibility_action='delete' OR NEW.paid_on IS NOT NULL THEN
        INSERT INTO staff_cleanup(entry) SELECT preview FROM installment_requests
          WHERE bill_id=NEW.bill_id AND decision='pending' ON CONFLICT DO NOTHING;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION close_billing_work() FROM PUBLIC;
CREATE TRIGGER close_billing_work AFTER INSERT ON bill_versions FOR EACH ROW
WHEN (NEW.visibility_action='delete' OR NEW.paid_on IS NOT NULL) EXECUTE FUNCTION close_billing_work();

-- Historical entries precede the series link, so enrollment emits only the
-- combined calculation. Later receipts send the current balance once.
CREATE FUNCTION announce_receipt() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
SET search_path FROM CURRENT AS $$
DECLARE movement record; b record; next_part record; msg text;
BEGIN
    IF NOT EXISTS (SELECT 1 FROM series_bills WHERE bill_id=NEW.bill_id)
       AND NOT EXISTS (SELECT 1 FROM installment_requests
           WHERE bill_id=NEW.bill_id AND decision IN ('pending','approved'))
       THEN RETURN NEW; END IF;
    SELECT e.kind,e.amount_minor,o.day INTO movement FROM finance_entries e
      JOIN finance_operations o ON o.id=e.operation_id
      WHERE e.bill_id=NEW.bill_id AND e.prior_version=NEW.version-1;
    IF NOT FOUND THEN RETURN NEW; END IF;
    SELECT f.*,s.title INTO b FROM finance_balances f JOIN services s ON s.id=f.service
        WHERE f.id=NEW.bill_id AND f.order_state IS DISTINCT FROM 'cancelled';
    IF NOT FOUND THEN RETURN NEW; END IF;
    msg:=b.title||' · '|| CASE WHEN movement.kind='payment' THEN 'Платёж учтён' ELSE 'Возврат учтён' END ||
        chr(10)||to_char(movement.day,'DD.MM.YYYY')||' · '||shift_amount(movement.amount_minor,b.currency)||
        chr(10)||CASE WHEN b.remaining_minor=0 THEN 'Счёт оплачен полностью.'
           ELSE 'Остаток по счёту · '||shift_amount(b.remaining_minor,b.currency) END;
    SELECT * INTO next_part FROM collection_dates WHERE bill_id=b.id ORDER BY deadline LIMIT 1;
    IF FOUND THEN
        msg:=msg||chr(10)||'К оплате до '||to_char(next_part.deadline,'DD.MM.YYYY')||
             ' · '||shift_amount(next_part.amount_minor,b.currency);
    END IF;
    PERFORM billing_notice(NEW.bill_id,msg);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION announce_receipt() FROM PUBLIC;
CREATE TRIGGER announce_receipt AFTER INSERT ON bill_versions FOR EACH ROW
WHEN (NEW.version>1 AND NEW.visibility_action IS NULL) EXECUTE FUNCTION announce_receipt();
