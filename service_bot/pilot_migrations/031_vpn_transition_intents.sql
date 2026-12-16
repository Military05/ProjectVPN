-- A scheduled tariff transition is part of the immutable confirmed checkout.
ALTER TABLE vpn_intents ADD COLUMN transition_id uuid UNIQUE;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'svc_bot') THEN
        GRANT INSERT (transition_id) ON vpn_intents TO svc_bot;
    END IF;
END
$$;
