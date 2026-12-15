-- Local staff accounts are separate from Telegram identities.
CREATE TABLE admins (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text UNIQUE NOT NULL CHECK (username ~ '^[a-z0-9._-]{3,48}$'),
    password_hash text NOT NULL,
    enabled boolean NOT NULL DEFAULT true
);
CREATE TABLE admin_sessions (
    token_hash bytea PRIMARY KEY CHECK(octet_length(token_hash)=32),
    admin_id bigint NOT NULL REFERENCES admins,
    expires_at timestamptz NOT NULL,
    last_seen timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX admin_session_expiry ON admin_sessions(expires_at);
CREATE INDEX admin_session_owner ON admin_sessions(admin_id);
CREATE TABLE login_windows (
    bucket bytea PRIMARY KEY,
    started_at timestamptz NOT NULL,
    attempts integer NOT NULL CHECK (attempts > 0)
);

-- Exactly one source. An order already identifies its client, service and creation time.
CREATE TABLE bills (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id bigint UNIQUE REFERENCES orders,
    manual_user bigint REFERENCES users,
    manual_service text REFERENCES services,
    manual_created_at timestamptz,
    request_id uuid UNIQUE,
    CHECK (
        (order_id IS NOT NULL AND num_nonnulls(manual_user, manual_service, manual_created_at, request_id)=0)
        OR
        (order_id IS NULL AND num_nonnulls(manual_user, manual_service, manual_created_at, request_id)=4)
    )
);
CREATE INDEX manual_by_user ON bills(manual_user) WHERE manual_user IS NOT NULL;

-- No mutable paid/overdue flags. The latest revision is authoritative.
CREATE TABLE bill_versions (
    bill_id bigint NOT NULL REFERENCES bills,
    version integer NOT NULL CHECK (version > 0),
    admin_id bigint REFERENCES admins,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    due_on date,
    promised_on date,
    paid_on date,
    PRIMARY KEY (bill_id, version),
    CHECK (admin_id IS NOT NULL OR (version=1 AND num_nonnulls(due_on,promised_on,paid_on)=0))
);
CREATE FUNCTION register_order() RETURNS trigger LANGUAGE plpgsql
SECURITY DEFINER SET search_path FROM CURRENT AS $$
DECLARE new_id bigint;
BEGIN
    INSERT INTO bills(order_id) VALUES (NEW.id) RETURNING id INTO new_id;
    INSERT INTO bill_versions(bill_id,version) VALUES(new_id,1);
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION register_order() FROM PUBLIC;
CREATE TRIGGER order_billing AFTER INSERT ON orders
FOR EACH ROW EXECUTE FUNCTION register_order();

WITH added AS (
    INSERT INTO bills(order_id) SELECT id FROM orders RETURNING id
)
INSERT INTO bill_versions(bill_id,version) SELECT id,1 FROM added;

-- Synchronize a Telegram cancellation with concurrent edits in the panel.
CREATE FUNCTION serialize_order_change() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(NEW.id);
    RETURN NEW;
END $$;
CREATE TRIGGER order_billing_lock BEFORE UPDATE OF state ON orders
FOR EACH ROW EXECUTE FUNCTION serialize_order_change();

CREATE VIEW current_bills AS
SELECT b.id, b.order_id, o.state AS order_state,
       COALESCE(o.client,b.manual_user) AS user_id,
       COALESCE(o.service,b.manual_service) AS service,
       COALESCE(o.created_at,b.manual_created_at) AS created_at,
       v.version, v.due_on, v.promised_on, v.paid_on
FROM bills b
LEFT JOIN orders o ON o.id=b.order_id
CROSS JOIN LATERAL (
    SELECT version,due_on,promised_on,paid_on FROM bill_versions
    WHERE bill_id=b.id ORDER BY version DESC LIMIT 1
) v;
