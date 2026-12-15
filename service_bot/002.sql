BEGIN IMMEDIATE;

-- Profile fields supplied by Telegram, including clients without a username.
ALTER TABLE users ADD COLUMN language_code TEXT;
ALTER TABLE users ADD COLUMN is_premium INTEGER CHECK(is_premium IN (0,1));

CREATE TABLE assignments (
    id INTEGER PRIMARY KEY,
    ticket INTEGER NOT NULL REFERENCES tickets,
    agent INTEGER NOT NULL REFERENCES users,
    started_at TEXT DEFAULT CURRENT_TIMESTAMP,
    ended_at TEXT
);
CREATE UNIQUE INDEX one_assignment ON assignments(ticket) WHERE ended_at IS NULL;
-- For legacy records only the last agent and the closure time are known.
INSERT INTO assignments(ticket,agent,started_at,ended_at)
SELECT id,agent,NULL,closed_at FROM tickets WHERE agent IS NOT NULL;

-- Keep the existing tickets.agent as the current/last assignee for v1 readers.
-- Maintain history on every change, including administrative handoff.
CREATE TRIGGER agent_change AFTER UPDATE OF agent ON tickets
WHEN NEW.agent IS NOT OLD.agent
BEGIN
    UPDATE assignments SET ended_at=CURRENT_TIMESTAMP
    WHERE ticket=NEW.id AND ended_at IS NULL;
    INSERT INTO assignments(ticket,agent)
    SELECT NEW.id,NEW.agent WHERE NEW.agent IS NOT NULL;
END;
CREATE TRIGGER agent_close AFTER UPDATE OF closed_at ON tickets
WHEN NEW.closed_at IS NOT NULL
BEGIN
    UPDATE assignments SET ended_at=CURRENT_TIMESTAMP
    WHERE ticket=NEW.id AND ended_at IS NULL;
END;

ALTER TABLE orders ADD COLUMN resolved_by INTEGER REFERENCES users;
ALTER TABLE orders ADD COLUMN resolved_at TEXT;
ALTER TABLE outbox ADD COLUMN order_id INTEGER REFERENCES orders CHECK(order_id IS NULL OR ticket IS NULL);
ALTER TABLE outbox ADD COLUMN prompt_service TEXT REFERENCES services
    CHECK(prompt_service IS NULL OR (ticket IS NULL AND order_id IS NULL));
CREATE INDEX open_by_service ON tickets(service,id) WHERE closed_at IS NULL;
CREATE INDEX active_orders ON orders(service,id) WHERE state='requested';

-- Prevent reusing old message IDs and pending deliveries with another bot/group.
CREATE TABLE installation (
    id INTEGER PRIMARY KEY CHECK(id=1),
    bot_id INTEGER NOT NULL,
    group_id INTEGER NOT NULL
);
CREATE TABLE forum_topics (
    service TEXT PRIMARY KEY NOT NULL REFERENCES services,
    topic INTEGER NOT NULL UNIQUE CHECK(topic>0)
);
PRAGMA user_version=2;
COMMIT;
