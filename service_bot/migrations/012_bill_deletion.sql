-- Deletion and restoration are separate, auditable revisions. The original
-- bill, order, tariff, receipts and refunds retain their identifiers.
ALTER TABLE bill_versions ADD COLUMN visibility_action text
    CHECK (visibility_action IS NULL OR (
        visibility_action IN ('delete','restore') AND version>1 AND admin_id IS NOT NULL
    ));

-- An ordinary edit must never implicitly restore a bill. In particular a
-- visibility change cannot double as an edit to payment dates.
CREATE FUNCTION check_bill_visibility() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
DECLARE
    prior bill_versions%ROWTYPE;
BEGIN
    IF NEW.version=1 THEN RETURN NEW; END IF;
    SELECT * INTO prior FROM bill_versions WHERE bill_id=NEW.bill_id
        ORDER BY version DESC LIMIT 1;
    IF NOT FOUND OR NEW.version<>prior.version+1
       OR (prior.visibility_action IS NOT DISTINCT FROM 'delete')
          <> (NEW.visibility_action IS NOT DISTINCT FROM 'restore')
       OR (NEW.visibility_action IS NOT NULL AND
           (NEW.due_on,NEW.promised_on,NEW.paid_on) IS DISTINCT FROM
           (prior.due_on,prior.promised_on,prior.paid_on)) THEN
        RAISE EXCEPTION 'Invalid bill revision' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER bill_visibility BEFORE INSERT ON bill_versions
    FOR EACH ROW EXECUTE FUNCTION check_bill_visibility();

-- Keep the existing dependency of finance_history and its joins on the
-- *complete* register. Only the operational views below omit removed bills.
ALTER VIEW current_bills RENAME TO bill_register;
ALTER VIEW finance_balances RENAME TO bill_ledger;

CREATE VIEW current_bills AS
SELECT b.* FROM bill_register b JOIN bill_versions v ON v.bill_id=b.id AND v.version=b.version
WHERE v.visibility_action IS DISTINCT FROM 'delete';

CREATE VIEW finance_balances AS
SELECT b.* FROM bill_ledger b JOIN bill_versions v ON v.bill_id=b.id AND v.version=b.version
WHERE v.visibility_action IS DISTINCT FROM 'delete';

-- The private schedule and confirmation functions resolve current_bills
-- and finance_balances by name. Rebind this catalog view explicitly as well.
CREATE OR REPLACE VIEW order_payments AS
SELECT order_id,paid_on,due_on,promised_on FROM current_bills WHERE order_id IS NOT NULL;
