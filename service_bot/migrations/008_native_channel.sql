-- Telegram owns comments and reactions. Retire only old operational queues
-- and public-menu tokens, keeping the channel binding and publication history.
DROP TRIGGER new_discussion ON news_settings;
DROP FUNCTION reset_discussion();
DROP TABLE discussion_removals, channel_actions, discussion_guard, news_greetings;

ALTER TABLE news_settings
    DROP COLUMN welcome_enabled,
    DROP COLUMN welcome_text,
    DROP COLUMN can_greet,
    ADD COLUMN channel_username text CHECK (channel_username ~ '^[A-Za-z][A-Za-z0-9_]{0,31}$'),
    ADD COLUMN reactions_enabled boolean,
    ADD CHECK (channel_id IS NOT NULL OR connection='manual');

-- Require a fresh confirmation from editors looking at the old preview.
UPDATE news_settings SET issue=NULL, version=version+1 WHERE id=1;
