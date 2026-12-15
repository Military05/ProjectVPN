-- Keep the original order state, tariff and fulfilment time for audit and undo.
-- Only the visibility trigger below can archive an order in the application.
ALTER TABLE orders ADD COLUMN archived boolean NOT NULL DEFAULT false;

DROP INDEX one_request;
CREATE UNIQUE INDEX one_request ON orders(client,service) WHERE state='requested' AND NOT archived;
DROP INDEX active_orders;
CREATE INDEX active_orders ON orders(service,id) WHERE state='requested' AND NOT archived;

-- All purchase checks, including the existing subscription trigger, read this view.
CREATE OR REPLACE VIEW order_access AS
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
    WHERE NOT o.archived
) period;

-- Only an existing private screen may be refreshed. Remember its exact outbox
-- identity so that navigation, support and a newer window always take priority.
CREATE TABLE order_window_refresh (
    entry bigint NOT NULL REFERENCES outbox(id),
    bill_id bigint NOT NULL REFERENCES bills(id),
    PRIMARY KEY (entry,bill_id)
);
CREATE VIEW order_window_targets AS
    SELECT r.entry,r.bill_id,b.order_id FROM order_window_refresh r
    JOIN bills b ON b.id=r.bill_id;

-- The panel only appends bill revisions. It cannot update arbitrary orders.
CREATE FUNCTION sync_order_archive() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
DECLARE
    linked bigint;
    customer bigint;
    hide boolean := NEW.visibility_action='delete';
BEGIN
    SELECT order_id INTO linked FROM bills WHERE id=NEW.bill_id;
    IF linked IS NULL THEN RETURN NEW; END IF;

    -- Same transaction lock as cancellation, fulfilment and ledger writes.
    -- Do not wait on a bot transaction which may already own the customer row.
    PERFORM pg_advisory_xact_lock(linked);
    SELECT client INTO STRICT customer FROM orders WHERE id=linked FOR NO KEY UPDATE NOWAIT;
    IF NOT hide THEN
        PERFORM 1 FROM users WHERE id=customer FOR NO KEY UPDATE NOWAIT;
    END IF;
    UPDATE orders SET archived=hide WHERE id=linked;

    -- one_request handles two pending requests. Also protect a live subscription
    -- on either side of a restore, using the original expiry without extending it.
    IF NOT hide AND EXISTS (
        SELECT 1 FROM order_access a JOIN order_access other
          ON (other.client,other.service)=(a.client,a.service) AND other.id<>a.id
        WHERE a.id=linked AND a.blocks_purchase AND other.blocks_purchase
    ) THEN
        RAISE EXCEPTION 'Restoring this order would create a duplicate subscription'
            USING ERRCODE='23505', CONSTRAINT='customer_subscription_active';
    END IF;

    INSERT INTO order_window_refresh(entry,bill_id)
    SELECT id, NEW.bill_id FROM outbox
    WHERE destination=customer AND topic IS NULL AND cover IS NOT NULL
      AND reply_assignment IS NULL AND ticket IS NULL
      AND (order_id IS NULL OR order_id=linked)
      AND ((sent_id IS NOT NULL AND window_started_at IS NOT NULL)
        OR (sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL))
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION sync_order_archive() FROM PUBLIC;

CREATE TRIGGER sync_order_archive AFTER INSERT ON bill_versions
    FOR EACH ROW WHEN (NEW.visibility_action IS NOT NULL)
    EXECUTE FUNCTION sync_order_archive();

-- Include bills already deleted in the panel before this release.
UPDATE orders o SET archived=true
FROM bill_register b JOIN bill_versions v ON (v.bill_id,v.version)=(b.id,b.version)
WHERE b.order_id=o.id AND v.visibility_action='delete';

INSERT INTO order_window_refresh(entry,bill_id)
SELECT w.id, b.id FROM orders o
    JOIN bills b ON b.order_id=o.id
    JOIN outbox w ON w.destination=o.client AND w.window_started_at IS NOT NULL
WHERE o.archived AND w.sent_id IS NOT NULL AND w.ticket IS NULL
  AND (w.order_id IS NULL OR w.order_id=o.id);
