-- Only delivered customer screens participate. Private staff prompts and
-- forum messages can never become edit or cleanup targets.
ALTER TABLE outbox
    DROP CONSTRAINT private_menu,
    ADD COLUMN window_started_at timestamptz,
    ADD COLUMN cleanup_id bigint,
    ADD COLUMN notify_client boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT customer_screen CHECK (
        (cover IS NULL AND edit_of IS NULL AND window_started_at IS NULL
         AND cleanup_id IS NULL AND NOT notify_client)
        OR (cover IS NOT NULL AND cover IN ('home','chatgpt','claude','vpn')
            AND destination>0 AND topic IS NULL AND keyboard IS NOT NULL
            AND reply_assignment IS NULL AND (edit_of IS NULL OR edit_of < id)
            AND (cleanup_id IS NULL OR cleanup_id>0))
    ),
    ADD CONSTRAINT retired_private_only CHECK (
        retired_sent_id IS NULL OR
        (destination>0 AND topic IS NULL AND reply_assignment IS NULL AND keyboard IS NOT NULL)
    );

CREATE UNIQUE INDEX one_private_window ON outbox(destination)
    WHERE window_started_at IS NOT NULL AND sent_id IS NOT NULL;
CREATE INDEX private_window_pending ON outbox(destination)
    WHERE cover IS NOT NULL AND sent_id IS NULL AND failed IS NULL AND retired_sent_id IS NULL;

-- Resolve the destination and message from the recorded delivery, never
-- from callback data. Removal is scheduled only in the success transaction.
CREATE TABLE window_cleanup (
    entry bigint REFERENCES outbox(id),
    incoming boolean NOT NULL,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts>=0),
    due double precision NOT NULL DEFAULT 0,
    PRIMARY KEY (entry,incoming)
);
CREATE INDEX cleanup_ready ON window_cleanup(due,entry);
