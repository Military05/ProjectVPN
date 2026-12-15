-- Only working cards can be edited. A payment preview, history page, draft,
-- closing receipt or staff member's original message is never a work card.
CREATE VIEW staff_work_cards AS
SELECT b.id,b.destination,b.sent_id,b.topic,b.ticket,b.order_id,b.keyboard,b.payload,
       b.photo_id IS NOT NULL AS photo,f.service,o.state,a.agent,s.waiting,t.client
FROM outbox b
JOIN installation i ON i.id=1 AND i.group_id=b.destination
JOIN forum_topics f ON f.topic=b.topic
LEFT JOIN tickets t ON t.id=b.ticket
LEFT JOIN support_status s ON s.ticket=t.id
LEFT JOIN assignments a ON a.ticket=t.id AND a.ended_at IS NULL
LEFT JOIN orders o ON o.id=b.order_id
WHERE b.destination<0 AND b.sent_id>0 AND b.failed IS NULL AND NOT b.ticket_summary
  AND b.staff_reader IS NULL AND b.group_prompt_for IS NULL
  AND NOT EXISTS (SELECT 1 FROM staff_cleanup c WHERE c.entry=b.id)
  AND ((t.service=f.service AND t.closed_at IS NULL
        AND (b.keyboard LIKE '%"respond:%' OR b.keyboard LIKE '%"write:%'))
    OR (o.service=f.service AND NOT o.archived
        AND (b.keyboard LIKE '%"contact:%' OR b.keyboard LIKE '%"defer"%')));

-- A transient menu is owned by the initiating employee. Revision guards against
-- a delayed Telegram response overwriting a newer choice. No message is sent.
CREATE TABLE staff_card_edits (
    entry bigint PRIMARY KEY REFERENCES outbox(id),
    revision bigint NOT NULL DEFAULT 1,
    due timestamptz NOT NULL DEFAULT clock_timestamp(),
    attempts integer NOT NULL DEFAULT 0,
    actor bigint REFERENCES users(id),
    token text,
    choices jsonb,
    expires_at timestamptz,
    CHECK (num_nonnulls(actor,token,choices,expires_at) IN (0,4))
);
CREATE INDEX staff_edit_schedule ON staff_card_edits(due);
INSERT INTO staff_card_edits(entry)
SELECT id FROM staff_work_cards WHERE state IS DISTINCT FROM 'cancelled';

-- Refresh controls on the original message, including after a private or
-- anonymous reply. Any conversation change invalidates a prepared reply.
CREATE FUNCTION refresh_staff_controls() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
DECLARE
    conversation bigint;
    purchase bigint;
BEGIN
    IF TG_TABLE_NAME='orders' THEN
        purchase:=NEW.id;
    ELSE
        conversation:=NEW.ticket;
    END IF;
    INSERT INTO staff_card_edits(entry)
    SELECT id FROM staff_work_cards WHERE ticket=conversation OR order_id=purchase
    ORDER BY id
    ON CONFLICT(entry) DO UPDATE SET revision=staff_card_edits.revision+1,
        due=clock_timestamp(),attempts=0,actor=NULL,token=NULL,choices=NULL,expires_at=NULL;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION refresh_staff_controls() FROM PUBLIC;
CREATE TRIGGER status_controls AFTER UPDATE ON support_status
    FOR EACH ROW EXECUTE FUNCTION refresh_staff_controls();
CREATE TRIGGER assignment_controls AFTER INSERT ON assignments
    FOR EACH ROW EXECUTE FUNCTION refresh_staff_controls();
CREATE TRIGGER order_controls AFTER UPDATE OF state ON orders
    FOR EACH ROW WHEN (OLD.state IS DISTINCT FROM NEW.state)
    EXECUTE FUNCTION refresh_staff_controls();

-- A first reply to a buyer can be recorded before the corresponding group
-- card has a Telegram ID. Reconcile that race only after successful delivery.
CREATE FUNCTION sync_delivered_staff_controls() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
BEGIN
    INSERT INTO staff_card_edits(entry)
    SELECT id FROM staff_work_cards WHERE id=NEW.id AND waiting
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION sync_delivered_staff_controls() FROM PUBLIC;
CREATE TRIGGER reconcile_staff_controls AFTER UPDATE OF sent_id ON outbox
    FOR EACH ROW WHEN (NEW.destination<0 AND NEW.ticket IS NOT NULL
       AND NEW.sent_id IS NOT NULL AND OLD.sent_id IS NULL
       AND NEW.keyboard IS NOT NULL AND NOT NEW.ticket_summary AND NEW.staff_reader IS NULL)
    EXECUTE FUNCTION sync_delivered_staff_controls();
