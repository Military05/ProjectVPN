-- A health check has a separate lifetime from the publication and welcome settings.
CREATE TABLE discussion_guard (
    id integer PRIMARY KEY REFERENCES news_settings,
    generation bigint NOT NULL DEFAULT 1,
    state text NOT NULL DEFAULT 'checking'
        CHECK (state IN ('checking','missing_rights','active','unavailable')),
    checked_at timestamptz,
    active_since timestamptz
);
INSERT INTO discussion_guard(id) VALUES(1);

-- This queue intentionally contains neither text nor user identities.
CREATE TABLE discussion_removals (
    discussion_id bigint NOT NULL CHECK (discussion_id < 0),
    message_id bigint NOT NULL CHECK (message_id > 0),
    generation bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (discussion_id, message_id)
);
CREATE INDEX discussion_removal_age ON discussion_removals(created_at);

-- A short-lived confirmation button belongs to one previously contacted client.
CREATE TABLE channel_actions (
    choice uuid PRIMARY KEY,
    client bigint NOT NULL REFERENCES users,
    service text NOT NULL REFERENCES services,
    source_chat bigint NOT NULL CHECK(source_chat<0),
    generation bigint NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT now()+interval '10 minutes'
);
CREATE INDEX channel_action_expiry ON channel_actions(expires_at);

CREATE FUNCTION reset_discussion() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    UPDATE discussion_guard SET generation=generation+1, state='checking',
        active_since=NULL, checked_at=NULL WHERE id=NEW.id;
    DELETE FROM discussion_removals;
    DELETE FROM channel_actions;
    RETURN NEW;
END $$;
CREATE TRIGGER new_discussion AFTER UPDATE OF channel_id,discussion_id,bot_id ON news_settings
FOR EACH ROW WHEN (OLD.channel_id IS DISTINCT FROM NEW.channel_id
    OR OLD.discussion_id IS DISTINCT FROM NEW.discussion_id OR OLD.bot_id IS DISTINCT FROM NEW.bot_id)
EXECUTE FUNCTION reset_discussion();
