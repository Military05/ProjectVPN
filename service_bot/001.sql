BEGIN IMMEDIATE;
CREATE TABLE users (
 id INTEGER PRIMARY KEY, username TEXT, first_name TEXT NOT NULL, last_name TEXT,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP, updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE services (id TEXT PRIMARY KEY, title TEXT UNIQUE NOT NULL);
INSERT INTO services VALUES ('claude','Claude'),('chatgpt','ChatGPT'),('vpn','VPN');
CREATE TABLE selection (
 user_id INTEGER PRIMARY KEY REFERENCES users, service TEXT NOT NULL REFERENCES services,
 mode TEXT NOT NULL CHECK(mode IN ('menu','support','order'))
);
CREATE TABLE tickets (
 id INTEGER PRIMARY KEY, client INTEGER NOT NULL REFERENCES users,
 service TEXT NOT NULL REFERENCES services, agent INTEGER REFERENCES users,
 created_at TEXT DEFAULT CURRENT_TIMESTAMP, closed_at TEXT, closed_by INTEGER REFERENCES users,
 CHECK ((closed_at IS NULL) = (closed_by IS NULL))
);
CREATE UNIQUE INDEX one_open ON tickets(client,service) WHERE closed_at IS NULL;
CREATE TABLE messages (
 id INTEGER PRIMARY KEY, ticket INTEGER NOT NULL REFERENCES tickets,
 sender INTEGER NOT NULL REFERENCES users, body TEXT NOT NULL, created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX history ON messages(ticket,id);
CREATE TABLE orders (
 id INTEGER PRIMARY KEY, client INTEGER NOT NULL REFERENCES users, service TEXT NOT NULL REFERENCES services,
 state TEXT DEFAULT 'requested' NOT NULL CHECK(state IN ('requested','cancelled','fulfilled')),
 created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE UNIQUE INDEX one_request ON orders(client,service) WHERE state='requested';
CREATE TABLE processed (id INTEGER PRIMARY KEY, received_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE outbox (
 id INTEGER PRIMARY KEY, destination INTEGER NOT NULL, topic INTEGER,
 ticket INTEGER REFERENCES tickets, payload TEXT NOT NULL, keyboard TEXT,
 attempts INTEGER NOT NULL DEFAULT 0, due REAL NOT NULL DEFAULT 0,
 sent_id INTEGER, failed TEXT, UNIQUE(destination,sent_id)
);
CREATE INDEX pending ON outbox(destination,id) WHERE sent_id IS NULL AND failed IS NULL;
PRAGMA user_version=1;
COMMIT;
