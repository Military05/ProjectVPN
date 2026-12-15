-- Only stored bot deliveries are eligible. Telegram IDs of staff originals,
-- customer messages and quoted messages are never cleanup targets.
CREATE TABLE staff_cleanup (
    entry bigint PRIMARY KEY REFERENCES outbox(id),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    due timestamptz NOT NULL DEFAULT now(),
    result text CHECK (result IN ('deleted','missing','edited','disabled','failed'))
);
CREATE INDEX staff_cleanup_pending ON staff_cleanup(due,entry) WHERE result IS NULL;
CREATE INDEX staff_order_entries ON outbox(order_id) WHERE destination<0 AND order_id IS NOT NULL;
CREATE INDEX staff_prompt_entries ON outbox(ticket) WHERE group_prompt_for IS NOT NULL;
CREATE INDEX staff_draft_expiry ON group_drafts(created_at) WHERE decision IS NULL;

CREATE TABLE staff_order_restore (
    order_id bigint PRIMARY KEY REFERENCES orders(id)
);

-- Include pending rows to suppress an obsolete send. If Telegram was already
-- handling the request the same job will see the ID once delivery commits.
CREATE VIEW staff_order_entries_scoped AS
SELECT b.id AS entry,o.id AS order_id,b.sent_id,o.archived
FROM outbox b JOIN installation i ON i.id=1 AND i.group_id=b.destination
JOIN orders o ON o.id=b.order_id
JOIN forum_topics f ON f.service=o.service AND f.topic=b.topic
WHERE b.destination<0 AND b.ticket IS NULL AND b.failed IS NULL;

CREATE FUNCTION archive_staff_cards() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
BEGIN
    IF NEW.archived THEN
        DELETE FROM staff_order_restore WHERE order_id=NEW.id;
        INSERT INTO staff_cleanup(entry)
        SELECT entry FROM staff_order_entries_scoped WHERE order_id=NEW.id
        ON CONFLICT DO NOTHING;
    ELSE
        -- A fast undo can keep an untouched original. Once an API request
        -- has started its result may be unknown, so retire that anchor forever.
        DELETE FROM staff_cleanup c USING staff_order_entries_scoped e
        WHERE c.entry=e.entry AND e.order_id=NEW.id AND c.attempts=0 AND c.result IS NULL;
        IF NEW.state='requested' THEN
            INSERT INTO staff_order_restore(order_id) VALUES(NEW.id) ON CONFLICT DO NOTHING;
        END IF;
    END IF;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION archive_staff_cards() FROM PUBLIC;
CREATE TRIGGER archive_staff_cards AFTER UPDATE OF archived ON orders
    FOR EACH ROW WHEN (OLD.archived IS DISTINCT FROM NEW.archived)
    EXECUTE FUNCTION archive_staff_cards();

INSERT INTO staff_cleanup(entry)
SELECT entry FROM staff_order_entries_scoped WHERE archived;

-- Keep the draft and the support transcript for history. Remove only the
-- temporary preview, never the message whose text or photo it displayed.
CREATE FUNCTION retire_staff_draft() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
BEGIN
    INSERT INTO staff_cleanup(entry) VALUES(NEW.preview) ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION retire_staff_draft() FROM PUBLIC;
CREATE TRIGGER retire_staff_draft AFTER UPDATE OF decision ON group_drafts
    FOR EACH ROW WHEN (NEW.decision IS NOT NULL)
    EXECUTE FUNCTION retire_staff_draft();

CREATE FUNCTION retire_staff_prompts() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
BEGIN
    INSERT INTO staff_cleanup(entry)
    SELECT id FROM outbox WHERE ticket=NEW.id AND group_prompt_for IS NOT NULL
    UNION ALL SELECT preview FROM group_drafts WHERE ticket=NEW.id AND decision IS NULL
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION retire_staff_prompts() FROM PUBLIC;
CREATE TRIGGER retire_staff_prompts AFTER UPDATE OF closed_at ON tickets
    FOR EACH ROW WHEN (NEW.closed_at IS NOT NULL)
    EXECUTE FUNCTION retire_staff_prompts();

INSERT INTO staff_cleanup(entry)
SELECT preview FROM group_drafts d JOIN tickets t ON t.id=d.ticket
WHERE d.decision IS NOT NULL OR t.closed_at IS NOT NULL
UNION ALL
SELECT b.id FROM outbox b JOIN tickets t ON t.id=b.ticket
WHERE b.group_prompt_for IS NOT NULL AND t.closed_at IS NOT NULL
ON CONFLICT DO NOTHING;
