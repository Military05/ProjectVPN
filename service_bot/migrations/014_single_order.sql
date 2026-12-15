-- The customer, not the product, owns the single slot. Never choose between
-- conflicting old requests by silently deleting an order or billing history.
CREATE UNIQUE INDEX one_customer_request ON orders(client) WHERE state='requested';
DROP INDEX one_request;
CREATE UNIQUE INDEX one_cart_item ON cart_items(client);

-- Calendar months on a fixed clock, independent of the database session's
-- timezone. Later price changes and payment promises cannot change the term.
CREATE VIEW order_access AS
SELECT period.*,
       state='requested' OR (expires_at IS NOT NULL AND expires_at > CURRENT_TIMESTAMP)
           AS blocks_purchase
FROM (
    SELECT o.id,o.client,o.service,o.state,o.created_at,
           CASE WHEN o.state='fulfilled' THEN
               ((o.resolved_at AT TIME ZONE 'UTC') + make_interval(months => v.duration_months))
                   AT TIME ZONE 'UTC'
           END AS expires_at
    FROM orders o
    LEFT JOIN order_tariffs ot ON ot.order_id=o.id
    LEFT JOIN tariff_versions v ON (v.tariff_id,v.version)=(ot.tariff_id,ot.version)
) period;

-- The partial unique index covers concurrent requests. A pending order
-- turning into an active subscription must also keep the slot occupied.
CREATE FUNCTION check_customer_subscription() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    PERFORM 1 FROM users WHERE id=NEW.client FOR NO KEY UPDATE;
    IF EXISTS (SELECT 1 FROM order_access
               WHERE client=NEW.client AND id<>NEW.id AND blocks_purchase) THEN
        RAISE EXCEPTION 'Subscription is still active'
            USING ERRCODE='23505', CONSTRAINT='customer_subscription_active';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_customer_subscription
    BEFORE INSERT OR UPDATE OF state,client ON orders
    FOR EACH ROW WHEN (NEW.state='requested')
    EXECUTE FUNCTION check_customer_subscription();
