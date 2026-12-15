-- Delivery metadata. Group staff prompts are addressed to one Telegram identity.
ALTER TABLE outbox
    ADD COLUMN group_prompt_for bigint REFERENCES users,
    ADD COLUMN group_reply_to bigint,
    ADD COLUMN receipt_for bigint,
    ADD COLUMN group_prompt_at timestamptz,
    ADD CONSTRAINT prompt_is_scoped CHECK (
        (group_prompt_for IS NULL AND group_prompt_at IS NULL) OR
        (group_prompt_for IS NOT NULL AND group_prompt_at IS NOT NULL
         AND destination<0 AND topic IS NOT NULL AND ticket IS NOT NULL AND keyboard IS NULL)
    ),
    ADD CONSTRAINT same_topic_reference CHECK (
        group_reply_to IS NULL OR (destination<0 AND topic IS NOT NULL AND group_reply_to>0)
    ),
    ADD CONSTRAINT staff_delivery_receipt CHECK (
        receipt_for IS NULL OR (destination>0 AND ticket IS NOT NULL AND receipt_for>0)
    );

-- Anonymous Telegram messages never establish staff identity. A signed-in staff
-- member must approve the immutable preview in that exact group and topic.
CREATE TABLE group_drafts (
    preview bigint PRIMARY KEY REFERENCES outbox,
    ticket bigint NOT NULL REFERENCES tickets,
    original bigint NOT NULL UNIQUE,
    required_agent bigint REFERENCES users,
    body text NOT NULL CHECK(char_length(body) BETWEEN 1 AND 3800),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    decided_by bigint REFERENCES users,
    decision text CHECK(decision IN ('send','discard')),
    CHECK ((decision IS NULL) = (decided_by IS NULL))
);
CREATE INDEX draft_ticket ON group_drafts(ticket) WHERE decision IS NULL;
