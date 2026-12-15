-- A confirmation is durable before the HTTP request. No FK to Family.orders or bill triggers.
CREATE TABLE vpn_intents (
    intent_id text PRIMARY KEY CHECK (intent_id ~ '^[A-Za-z0-9_-]{10}$'),
    client bigint NOT NULL REFERENCES users(id),
    tariff_id bigint NOT NULL CHECK (tariff_id > 0),
    server_id bigint NOT NULL CHECK (server_id > 0),
    confirmed_offer text NOT NULL CHECK (confirmed_offer ~ '^[A-Za-z0-9_-]{16}$'),
    idempotency_key text UNIQUE NOT NULL
        CHECK (idempotency_key = 'tg-ui2:' || client || ':' || tariff_id || ':' || intent_id),
    state text NOT NULL DEFAULT 'offered' CHECK (state IN ('offered','queued','linked','rejected')),
    payment_order_id bigint UNIQUE CHECK (payment_order_id > 0),
    failure text CHECK (failure IN ('offer_changed','sales_paused','capacity_unavailable','conflict','not_found')),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    confirmed_at timestamptz,
    due timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    CHECK ((state = 'linked') = (payment_order_id IS NOT NULL)),
    CHECK ((state = 'rejected') = (failure IS NOT NULL)),
    CHECK ((state = 'offered') = (confirmed_at IS NULL))
);
CREATE UNIQUE INDEX vpn_pending_client ON vpn_intents(client) WHERE state = 'queued';
CREATE INDEX vpn_pending_due ON vpn_intents(due) WHERE state = 'queued';
