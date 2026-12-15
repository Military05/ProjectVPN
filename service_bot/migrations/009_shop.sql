-- A plan belongs to one service for its lifetime. Changes append a revision.
CREATE TABLE tariffs (
    id integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    service text NOT NULL REFERENCES services,
    request_id uuid NOT NULL UNIQUE
);
CREATE INDEX tariffs_by_service ON tariffs(service,id);

CREATE TABLE tariff_versions (
    tariff_id integer NOT NULL REFERENCES tariffs,
    version integer NOT NULL CHECK (version > 0),
    title text NOT NULL CHECK (char_length(btrim(title)) BETWEEN 1 AND 48
                               AND title !~ '[[:cntrl:]]'),
    description text NOT NULL DEFAULT '' CHECK (char_length(description) <= 360),
    duration_months smallint NOT NULL CHECK (duration_months BETWEEN 1 AND 120),
    price_minor bigint CHECK (price_minor BETWEEN 1 AND 9999999999),
    currency text NOT NULL DEFAULT 'RUB' CHECK (currency IN ('RUB','EUR','USD')),
    active boolean NOT NULL DEFAULT true,
    admin_id bigint REFERENCES admins,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (tariff_id,version),
    CHECK (version=1 OR admin_id IS NOT NULL)
);
CREATE VIEW current_tariffs AS
SELECT t.id,t.service,v.version,v.title,v.description,v.duration_months,
       v.price_minor,v.currency,v.active,v.admin_id,v.changed_at
FROM tariffs t CROSS JOIN LATERAL (
    SELECT * FROM tariff_versions WHERE tariff_id=t.id ORDER BY version DESC LIMIT 1
) v;

-- No price has been approved. NULL means a quote is needed, never free.
DO $$
DECLARE
    plan record;
    new_id integer;
BEGIN
    FOR plan IN SELECT * FROM (VALUES ('claude',1),('chatgpt',1),('vpn',1),
                                      ('vpn',3),('vpn',12)) AS initial(service,months)
    LOOP
        INSERT INTO tariffs(service, request_id) VALUES(plan.service, gen_random_uuid())
            RETURNING id INTO new_id;
        INSERT INTO tariff_versions(tariff_id,version,title,duration_months)
            VALUES(new_id,1,'Подписка',plan.months);
    END LOOP;
END $$;

-- Distinct line identities invalidate an earlier checkout after remove/re-add.
CREATE TABLE cart_items (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client bigint NOT NULL REFERENCES users,
    tariff_id integer NOT NULL,
    version integer NOT NULL,
    FOREIGN KEY(tariff_id,version) REFERENCES tariff_versions,
    UNIQUE (client,tariff_id)
);
-- Old orders and manual bills have no tariff. New orders retain the exact offer.
CREATE TABLE order_tariffs (
    order_id bigint PRIMARY KEY REFERENCES orders,
    tariff_id integer NOT NULL,
    version integer NOT NULL,
    FOREIGN KEY(tariff_id,version) REFERENCES tariff_versions
);
CREATE INDEX customer_order_history ON orders(client,id DESC);

CREATE FUNCTION validate_order_tariff() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM current_tariffs t JOIN orders o ON o.service=t.service
        WHERE o.id=NEW.order_id AND t.id=NEW.tariff_id AND t.version=NEW.version AND t.active
    ) THEN
        RAISE EXCEPTION 'Invalid order tariff' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER validate_order_tariff BEFORE INSERT ON order_tariffs
FOR EACH ROW EXECUTE FUNCTION validate_order_tariff();

-- The bot needs only the payment dates of orders, never a manual bill or the ledger.
CREATE VIEW order_payments AS
SELECT order_id,paid_on,due_on,promised_on FROM current_bills WHERE order_id IS NOT NULL;
