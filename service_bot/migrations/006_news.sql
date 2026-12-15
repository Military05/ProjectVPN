-- Only the installation operator may bind a channel or change a destination.
CREATE TABLE news_settings (
    id integer PRIMARY KEY CHECK (id = 1),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    bot_id bigint CHECK (bot_id > 0),
    bot_username text CHECK (bot_username ~ '^[A-Za-z0-9_]{5,32}$'),
    channel_id bigint CHECK (channel_id < 0),
    channel_title text,
    connection text NOT NULL DEFAULT 'manual'
        CHECK (connection IN ('manual','waiting_for_channel','waiting_for_group')),
    CHECK (connection='manual' OR (channel_id IS NOT NULL AND NOT can_greet)),
    discussion_id bigint CHECK (discussion_id < 0 AND discussion_id <> channel_id),
    discussion_title text,
    can_greet boolean NOT NULL DEFAULT false,
    welcome_enabled boolean NOT NULL DEFAULT false,
    welcome_text text NOT NULL DEFAULT 'Привет, {name}! 👋 Выберите нужный раздел ниже.'
        CHECK (char_length(btrim(welcome_text)) BETWEEN 1 AND 600),
    issue text,
    changed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (channel_id IS NULL OR (bot_id IS NOT NULL AND bot_username IS NOT NULL AND channel_title IS NOT NULL)),
    CHECK (NOT can_greet OR (channel_id IS NOT NULL AND discussion_id IS NOT NULL)),
    CHECK (NOT welcome_enabled OR can_greet)
);
INSERT INTO news_settings(id) VALUES(1);

CREATE FUNCTION news_settings_changed() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    NEW.changed_at := clock_timestamp();
    RETURN NEW;
END $$;
CREATE TRIGGER mark_news_settings BEFORE UPDATE ON news_settings
FOR EACH ROW EXECUTE FUNCTION news_settings_changed();

-- The target confirmed by the publisher is immutable while a post is in flight.
CREATE TABLE news_posts (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    request_id uuid NOT NULL UNIQUE,
    author_id bigint NOT NULL REFERENCES admins,
    title text NOT NULL CHECK (char_length(btrim(title)) BETWEEN 1 AND 120),
    body text NOT NULL CHECK (char_length(btrim(body)) BETWEEN 1 AND 3600),
    version integer NOT NULL DEFAULT 1 CHECK (version > 0),
    state text NOT NULL DEFAULT 'draft'
        CHECK (state IN ('draft','queued','sending','published','failed','uncertain')),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    publisher_id bigint REFERENCES admins,
    channel_id bigint CHECK (channel_id < 0),
    bot_id bigint CHECK (bot_id > 0),
    published_at timestamptz,
    link text,
    error text,
    sent_id bigint CHECK (sent_id > 0),
    due timestamptz NOT NULL DEFAULT now(),
    CHECK (num_nonnulls(publisher_id,channel_id,bot_id) = CASE WHEN state='draft' THEN 0 ELSE 3 END),
    CHECK ((state='published') = (sent_id IS NOT NULL)),
    CHECK ((state='published') = (published_at IS NOT NULL)),
    CHECK (link IS NULL OR state='published'),
    UNIQUE(channel_id,sent_id)
);
CREATE INDEX news_recent ON news_posts(updated_at DESC, id DESC);
CREATE INDEX news_due ON news_posts(due,id) WHERE state='queued';

-- Join notifications do not populate user profiles, tickets or the staff outbox.
CREATE TABLE news_greetings (
    discussion_id bigint NOT NULL CHECK (discussion_id < 0),
    user_id bigint NOT NULL CHECK (user_id > 0),
    joined_at timestamptz NOT NULL,
    first_name text CHECK (char_length(first_name) BETWEEN 1 AND 80),
    settings_version integer NOT NULL,
    state text NOT NULL DEFAULT 'queued' CHECK (state IN ('queued','sending','done')),
    PRIMARY KEY (discussion_id, user_id)
);
CREATE INDEX greetings_due ON news_greetings(joined_at) WHERE state='queued';
CREATE INDEX greetings_expiry ON news_greetings(joined_at);

-- No API or worker retry can resurrect a post of unknown delivery, or rewrite
-- an already approved body/destination between approval and delivery.
CREATE FUNCTION guard_news_post() RETURNS trigger LANGUAGE plpgsql
SET search_path FROM CURRENT AS $$
BEGIN
    IF OLD.state IN ('published','uncertain') OR (
        OLD.state IN ('queued','sending') AND (
            ROW(OLD.title,OLD.body,OLD.bot_id,OLD.channel_id,OLD.publisher_id)
            IS DISTINCT FROM ROW(NEW.title,NEW.body,NEW.bot_id,NEW.channel_id,NEW.publisher_id)
            OR NEW.state='draft'
        )
    ) THEN
        RAISE EXCEPTION 'Immutable news post' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER freeze_news_post BEFORE UPDATE ON news_posts
FOR EACH ROW EXECUTE FUNCTION guard_news_post();
