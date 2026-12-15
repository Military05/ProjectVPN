-- Immutable commands. One confirmation can both set a missing price and
-- record a receipt. A retry of that confirmation cannot create either twice.
CREATE TABLE finance_operations (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id uuid NOT NULL UNIQUE,
    request_hash bytea NOT NULL CHECK (octet_length(request_hash)=32),
    admin_id bigint NOT NULL REFERENCES admins,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    day date NOT NULL CHECK (day BETWEEN '1900-01-01' AND '9999-12-31'),
    note text NOT NULL CHECK (char_length(note)<=160 AND note !~ '[[:cntrl:]]')
);
CREATE INDEX finance_days ON finance_operations(day DESC,id DESC);

-- Only bills without an immutable tariff price need a quote. A correction
-- creates a new revision before the first receipt. Never touch the catalogue.
CREATE TABLE bill_quotes (
    operation_id bigint PRIMARY KEY REFERENCES finance_operations,
    bill_id bigint NOT NULL REFERENCES bills,
    amount_minor bigint NOT NULL CHECK (amount_minor BETWEEN 1 AND 9999999999),
    currency text NOT NULL CHECK (currency IN ('RUB','EUR','USD'))
);
CREATE INDEX quotes_by_bill ON bill_quotes(bill_id,operation_id DESC);

-- Receipts and refunds inherit service and currency through the bill.
-- An expense can be charged to a single service or shared (NULL).
CREATE TABLE finance_entries (
    operation_id bigint PRIMARY KEY REFERENCES finance_operations,
    kind text NOT NULL CHECK (kind IN ('payment','refund','expense')),
    amount_minor bigint NOT NULL CHECK (amount_minor BETWEEN 1 AND 9999999999),
    bill_id bigint,
    prior_version integer,
    FOREIGN KEY (bill_id,prior_version) REFERENCES bill_versions(bill_id,version) MATCH FULL,
    expense_service text REFERENCES services,
    expense_currency text CHECK (expense_currency IN ('RUB','EUR','USD')),
    CHECK (CASE WHEN kind='expense' THEN bill_id IS NULL AND expense_currency IS NOT NULL
           ELSE bill_id IS NOT NULL AND expense_service IS NULL AND expense_currency IS NULL END)
);
CREATE INDEX entries_by_bill ON finance_entries(bill_id,operation_id DESC)
    WHERE bill_id IS NOT NULL;
CREATE TABLE finance_voids (
    operation_id bigint PRIMARY KEY REFERENCES finance_entries,
    admin_id bigint NOT NULL REFERENCES admins,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE VIEW finance_prices AS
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

CREATE VIEW finance_balances AS
SELECT b.*, coalesce('@'||u.username, nullif(concat_ws(' ',u.first_name,u.last_name),''), u.id::text) AS client,
       p.expected_minor,p.currency,e.payments,e.refunds,e.entry_count,e.last_entry_id,
       p.expected_minor-e.payments+e.refunds AS remaining_minor
FROM current_bills b JOIN users u ON u.id=b.user_id
JOIN finance_prices p ON p.id=b.id
CROSS JOIN LATERAL (
    SELECT COALESCE(sum(amount_minor) FILTER (WHERE kind='payment' AND v.operation_id IS NULL),0)::bigint AS payments,
           COALESCE(sum(amount_minor) FILTER (WHERE kind='refund' AND v.operation_id IS NULL),0)::bigint AS refunds,
           count(*) AS entry_count,
           max(f.operation_id) FILTER (WHERE v.operation_id IS NULL) AS last_entry_id
    FROM finance_entries f LEFT JOIN finance_voids v USING (operation_id) WHERE f.bill_id=b.id
) e;

CREATE VIEW finance_history AS
SELECT op.id,e.kind,op.day,e.amount_minor,
       coalesce(q.currency,t.currency,e.expense_currency) AS currency,
       coalesce(b.service,e.expense_service) AS service,
       op.note,a.username AS actor,e.bill_id,
       coalesce('@'||u.username, nullif(concat_ws(' ',u.first_name,u.last_name),''), u.id::text) AS client,
       v.operation_id IS NOT NULL AS voided, va.username AS voided_by, v.created_at AS voided_at
FROM finance_entries e JOIN finance_operations op ON op.id=e.operation_id
JOIN admins a ON a.id=op.admin_id
LEFT JOIN current_bills b ON b.id=e.bill_id
LEFT JOIN users u ON u.id=b.user_id
LEFT JOIN order_tariffs ot ON ot.order_id=b.order_id
LEFT JOIN tariff_versions t ON t.tariff_id=ot.tariff_id AND t.version=ot.version
-- Historical currency stays unchanged even if the first receipt is voided
-- and the replacement quote uses another currency.
LEFT JOIN LATERAL (
    SELECT currency FROM bill_quotes WHERE bill_id=e.bill_id
    AND operation_id<=e.operation_id ORDER BY operation_id DESC LIMIT 1
) q ON e.bill_id IS NOT NULL
LEFT JOIN finance_voids v ON v.operation_id=e.operation_id
LEFT JOIN admins va ON va.id=v.admin_id;
