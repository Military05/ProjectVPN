-- An empty ticket (e.g. a staff-initiated contact) has no outstanding question.
CREATE TABLE support_status (
    ticket bigint PRIMARY KEY REFERENCES tickets(id),
    waiting boolean NOT NULL DEFAULT false,
    unanswered_since timestamptz,
    CHECK (NOT waiting OR unanswered_since IS NULL)
);
CREATE INDEX support_overdue ON support_status(unanswered_since,ticket)
    WHERE unanswered_since IS NOT NULL;

-- Give the team a full response interval after upgrading.
INSERT INTO support_status(ticket,waiting,unanswered_since)
SELECT t.id,coalesce(m.from_staff,false),
       CASE WHEN NOT m.from_staff THEN statement_timestamp() END
FROM tickets t
LEFT JOIN LATERAL (
    SELECT from_staff FROM messages WHERE ticket=t.id ORDER BY id DESC LIMIT 1
) m ON true
WHERE t.closed_at IS NULL;

CREATE FUNCTION support_ticket_status() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
BEGIN
    INSERT INTO support_status(ticket) VALUES(NEW.id)
    ON CONFLICT(ticket) DO UPDATE SET waiting=false,unanswered_since=NULL;
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION support_ticket_status() FROM PUBLIC;
CREATE TRIGGER support_ticket_created AFTER INSERT ON tickets
    FOR EACH ROW EXECUTE FUNCTION support_ticket_status();
CREATE TRIGGER support_ticket_closed AFTER UPDATE OF closed_at ON tickets
    FOR EACH ROW WHEN (NEW.closed_at IS DISTINCT FROM OLD.closed_at)
    EXECUTE FUNCTION support_ticket_status();

CREATE FUNCTION support_message_status() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
BEGIN
    -- Legacy imports mark staff messages after loading the transcript.
    IF TG_OP='UPDATE' AND EXISTS (
        SELECT 1 FROM messages WHERE ticket=NEW.ticket AND id>NEW.id
    ) THEN
        RETURN NEW;
    END IF;
    UPDATE support_status SET waiting=NEW.from_staff,
        unanswered_since=CASE WHEN NOT NEW.from_staff
            THEN coalesce(unanswered_since,statement_timestamp()) END
    WHERE ticket=NEW.ticket AND EXISTS (
        SELECT 1 FROM tickets WHERE id=NEW.ticket AND closed_at IS NULL
    );
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION support_message_status() FROM PUBLIC;
CREATE TRIGGER support_message_received AFTER INSERT OR UPDATE OF from_staff ON messages
    FOR EACH ROW EXECUTE FUNCTION support_message_status();

-- Closing ends the assignment too. Only a release to the live queue restarts time.
CREATE FUNCTION support_assignment_released() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path FROM CURRENT AS $$
BEGIN
    UPDATE support_status SET waiting=false,unanswered_since=statement_timestamp()
    WHERE ticket=NEW.ticket AND EXISTS (
        SELECT 1 FROM tickets WHERE id=NEW.ticket AND closed_at IS NULL
    );
    RETURN NEW;
END $$;
REVOKE ALL ON FUNCTION support_assignment_released() FROM PUBLIC;
CREATE TRIGGER support_released AFTER UPDATE OF ended_at ON assignments
    FOR EACH ROW WHEN (OLD.ended_at IS NULL AND NEW.ended_at IS NOT NULL)
    EXECUTE FUNCTION support_assignment_released();

-- A single mutable, silent notice per service. Keep the actual delivery route so
-- an installation change can never retarget an edit or deletion to another chat.
CREATE TABLE support_reminders (
    service text PRIMARY KEY REFERENCES forum_topics(service),
    destination bigint NOT NULL CHECK (destination<0),
    topic bigint NOT NULL CHECK (topic>0),
    sent_id bigint CHECK (sent_id>0),
    displayed bigint NOT NULL DEFAULT 0 CHECK (displayed>=0),
    card bigint CHECK (card>0),
    uncertain boolean NOT NULL DEFAULT false,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts>=0),
    due timestamptz NOT NULL DEFAULT now(),
    UNIQUE(destination,topic),
    UNIQUE(destination,sent_id),
    CHECK (NOT uncertain OR sent_id IS NULL)
);
