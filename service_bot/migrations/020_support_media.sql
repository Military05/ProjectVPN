-- Only Telegram PhotoSize file IDs received by this installation. Never URLs,
-- local paths, bot credentials or download links.
CREATE DOMAIN telegram_photo_id AS text
    CHECK (char_length(VALUE) BETWEEN 1 AND 512 AND VALUE COLLATE "C" ~ '^[A-Za-z0-9_-]+$');
ALTER TABLE messages ADD COLUMN photo_id telegram_photo_id;
ALTER TABLE outbox
    ADD COLUMN photo_id telegram_photo_id,
    ADD COLUMN staff_reader bigint REFERENCES users(id),
    ADD COLUMN history_at timestamptz,
    ADD COLUMN ticket_summary boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT support_media_only CHECK (
        photo_id IS NULL OR (order_id IS NULL AND reply_assignment IS NULL
          AND group_prompt_for IS NULL AND keyboard IS NOT NULL AND
          ((destination>0 AND topic IS NULL AND cover IS NOT NULL) OR
           (destination<0 AND topic IS NOT NULL)))
    ),
    ADD CONSTRAINT staff_history_only CHECK (
        (staff_reader IS NULL AND history_at IS NULL AND NOT ticket_summary) OR
        (destination<0 AND topic IS NOT NULL AND ticket IS NOT NULL
          AND keyboard IS NOT NULL AND group_prompt_for IS NULL AND
          ((staff_reader IS NOT NULL AND history_at IS NOT NULL AND NOT ticket_summary)
           OR (staff_reader IS NULL AND history_at IS NULL AND ticket_summary)))
    );

CREATE INDEX history_reader ON outbox(ticket,staff_reader,id) WHERE staff_reader IS NOT NULL;
CREATE INDEX history_expiry ON outbox(history_at) WHERE history_at IS NOT NULL;
CREATE INDEX staff_ticket_cards ON outbox(ticket,id) WHERE destination<0 AND ticket IS NOT NULL;
CREATE VIEW expired_staff_history AS
    SELECT w.id AS entry FROM outbox w WHERE w.staff_reader IS NOT NULL
      AND w.sent_id IS NOT NULL AND w.history_at < now() - interval '10 minutes'
      AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=w.id);

-- A failed replacement must never discard the last readable card.
-- Preserve the summary with history access even when the transcript is long.
CREATE FUNCTION retire_staff_cards() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
BEGIN
    IF NEW.staff_reader IS NOT NULL THEN
        INSERT INTO staff_cleanup(entry)
        SELECT id FROM outbox WHERE ticket=NEW.ticket AND staff_reader=NEW.staff_reader
          AND destination=NEW.destination AND topic=NEW.topic AND id<NEW.id
          AND sent_id IS NOT NULL
        ON CONFLICT DO NOTHING;
    ELSIF NEW.ticket_summary AND EXISTS (
        SELECT 1 FROM tickets WHERE id=NEW.ticket AND closed_at IS NOT NULL
    ) THEN
        INSERT INTO staff_cleanup(entry)
        SELECT id FROM outbox WHERE ticket=NEW.ticket AND destination=NEW.destination
          AND topic=NEW.topic AND id<NEW.id AND sent_id IS NOT NULL
          AND NOT ticket_summary AND staff_reader IS NULL
          AND group_prompt_for IS NULL AND keyboard IS NOT NULL
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION retire_staff_cards() FROM PUBLIC;
CREATE TRIGGER retire_staff_cards AFTER UPDATE OF sent_id ON outbox
    FOR EACH ROW WHEN (NEW.sent_id IS NOT NULL AND OLD.sent_id IS NULL
        AND (NEW.staff_reader IS NOT NULL OR NEW.ticket_summary))
    EXECUTE FUNCTION retire_staff_cards();
