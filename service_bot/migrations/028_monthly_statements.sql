-- The billing anniversary is independent of collection deadlines, receipts
-- and installment dates. Only active series with visible invoices qualify.
CREATE INDEX series_bills_by_cycle ON series_bills(cycle_on);
CREATE VIEW monthly_statement_targets AS
SELECT s.customer AS user_id,x.cycle_on
FROM billing_series s JOIN series_bills x ON x.series_id=s.id
JOIN current_bills b ON b.id=x.bill_id AND b.user_id=s.customer AND b.service=s.service
WHERE s.stopped_at IS NULL AND b.order_state IS DISTINCT FROM 'cancelled';

-- Disclose just the selected customer's own lines, never notes, operators,
-- credentials, other customers or the unrestricted finance ledger.
CREATE FUNCTION customer_monthly_statements(customer_id bigint,cycle_day date)
RETURNS TABLE (
    id bigint, version integer, service text, currency text, start_on date,
    first_due date, monthly_minor bigint, expected_minor bigint, remaining_minor bigint,
    due_on date, promised_on date, paid_on date, movements jsonb, installment text,
    parts jsonb, decision text
) LANGUAGE sql STABLE STRICT SECURITY DEFINER SET search_path FROM CURRENT AS $$
    SELECT b.id,b.version,b.service,b.currency,s.start_on,s.first_due,s.monthly_minor,
        b.expected_minor,b.remaining_minor,b.due_on,b.promised_on,b.paid_on,
        coalesce((SELECT jsonb_agg(jsonb_build_object('day',o.day,'kind',e.kind,'amount',e.amount_minor)
                         ORDER BY o.day,e.operation_id)
                  FROM finance_entries e JOIN finance_operations o ON o.id=e.operation_id
                  WHERE e.bill_id=b.id AND e.kind IN ('payment','refund')
                    AND NOT EXISTS(SELECT 1 FROM finance_voids v WHERE v.operation_id=e.operation_id)),
                 '[]'::jsonb),
        i.decision,i.parts,r.decision
    FROM billing_series s JOIN series_bills x ON x.series_id=s.id
    JOIN finance_balances b ON b.id=x.bill_id AND b.user_id=s.customer AND b.service=s.service
    LEFT JOIN installment_status i ON i.bill_id=b.id
    LEFT JOIN payment_requests r ON (r.bill_id,r.revision)=(b.id,b.version)
    WHERE s.customer=customer_id AND x.cycle_on=cycle_day AND s.stopped_at IS NULL
      AND b.order_state IS DISTINCT FROM 'cancelled'
    ORDER BY b.service,b.id
$$;
REVOKE ALL ON FUNCTION customer_monthly_statements(bigint,date) FROM PUBLIC;
