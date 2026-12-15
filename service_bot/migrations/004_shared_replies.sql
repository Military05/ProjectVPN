-- Staff reply prompts are bound to a specific assignment, not a customer's chat state.
ALTER TABLE outbox ADD COLUMN reply_assignment bigint REFERENCES assignments,
    ADD CONSTRAINT staff_prompt_only CHECK (
        reply_assignment IS NULL OR (destination>0 AND topic IS NULL AND
        num_nonnulls(ticket,order_id,prompt_service)=0)
    );
-- A Telegram account can be both a staff member and a test customer.
ALTER TABLE messages ADD COLUMN from_staff boolean NOT NULL DEFAULT false;
UPDATE messages m SET from_staff=true FROM tickets t
WHERE m.ticket=t.id AND m.sender<>t.client;
