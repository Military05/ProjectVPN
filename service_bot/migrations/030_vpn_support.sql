-- A single current Family conversation may cover several independent ProjectVPN orders.
CREATE TABLE vpn_ticket_orders (
    ticket bigint NOT NULL REFERENCES tickets(id),
    payment_order_id bigint NOT NULL CHECK (payment_order_id > 0),
    linked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    desired text NOT NULL DEFAULT 'opened' CHECK (desired IN ('opened','answered','closed')),
    synced text CHECK (synced IN ('opened','answered','closed')),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    due timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ticket,payment_order_id)
);
CREATE INDEX vpn_case_sync ON vpn_ticket_orders(due) WHERE desired IS DISTINCT FROM synced;

-- Staff can see the link and status without direct access to private Telegram messages.
CREATE VIEW vpn_cases AS
    SELECT t.client,v.ticket,v.payment_order_id,v.linked_at,v.desired,v.synced
    FROM vpn_ticket_orders v JOIN tickets t ON v.ticket=t.id WHERE t.service='vpn';
