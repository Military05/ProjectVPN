-- A customer can have one pending request per service, regardless of tariff.
CREATE UNIQUE INDEX one_request ON orders(client,service) WHERE state='requested';
DROP INDEX one_customer_request;

CREATE OR REPLACE FUNCTION check_customer_subscription() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    PERFORM 1 FROM users WHERE id=NEW.client FOR NO KEY UPDATE;
    IF EXISTS (SELECT 1 FROM order_access
               WHERE client=NEW.client AND service=NEW.service
                 AND id<>NEW.id AND blocks_purchase) THEN
        RAISE EXCEPTION 'This service is already ordered or active'
            USING ERRCODE='23505', CONSTRAINT='customer_subscription_active';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER check_customer_subscription ON orders;
CREATE TRIGGER check_customer_subscription
    BEFORE INSERT OR UPDATE OF state,client,service ON orders
    FOR EACH ROW WHEN (NEW.state='requested')
    EXECUTE FUNCTION check_customer_subscription();

-- The service is determined by the tariff. Serialize changes on the same
-- customer without duplicating the service key in each cart line.
DROP INDEX one_cart_item;
CREATE FUNCTION check_cart_service() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    PERFORM 1 FROM users WHERE id=NEW.client FOR NO KEY UPDATE;
    IF EXISTS (
        SELECT 1 FROM cart_items c
        JOIN current_tariffs existing ON existing.id=c.tariff_id
        JOIN current_tariffs chosen ON chosen.service=existing.service
        WHERE c.client=NEW.client AND c.id<>NEW.id AND chosen.id=NEW.tariff_id
    ) THEN
        RAISE EXCEPTION 'Only one tariff per service is allowed in the cart'
            USING ERRCODE='23505', CONSTRAINT='cart_service_unique';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER check_cart_service
    BEFORE INSERT OR UPDATE OF client,tariff_id ON cart_items
    FOR EACH ROW EXECUTE FUNCTION check_cart_service();
