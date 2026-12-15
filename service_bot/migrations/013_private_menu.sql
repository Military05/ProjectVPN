-- Only a private navigation screen may be changed in place. Keep delivery
-- snapshots, but expose a Telegram message ID to just one active keyboard.
ALTER TABLE outbox
    ADD COLUMN cover text,
    ADD COLUMN edit_of bigint REFERENCES outbox(id),
    ADD COLUMN retired_sent_id bigint,
    ADD CONSTRAINT private_menu CHECK (
        (cover IS NULL AND edit_of IS NULL AND retired_sent_id IS NULL) OR
        (cover IS NOT NULL AND cover IN ('home','chatgpt','claude','vpn')
         AND destination > 0 AND topic IS NULL AND keyboard IS NOT NULL
         AND ticket IS NULL AND reply_assignment IS NULL AND order_id IS NULL
         AND (edit_of IS NULL OR edit_of < id))
    ),
    ADD CONSTRAINT retired_menu CHECK (
        retired_sent_id IS NULL OR (retired_sent_id > 0 AND sent_id IS NULL AND failed IS NULL)
    );

DROP INDEX pending;
DROP INDEX pending_by_id;
CREATE INDEX pending ON outbox(destination, topic, id)
    WHERE sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL;
CREATE INDEX pending_by_id ON outbox(id)
    WHERE sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL;
CREATE UNIQUE INDEX one_pending_edit ON outbox(edit_of)
    WHERE edit_of IS NOT NULL AND sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL;
