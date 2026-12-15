-- Reminder scheduling needs only an owner and an effective payment date.
-- finance_balances already excludes deleted bills and exposes the net balance.
CREATE VIEW payment_reminder_targets AS
SELECT user_id, greatest(due_on, promised_on) AS deadline
FROM finance_balances
WHERE paid_on IS NULL AND order_state IS DISTINCT FROM 'cancelled'
  AND (remaining_minor IS NULL OR remaining_minor > 0)
  AND (due_on IS NOT NULL OR promised_on IS NOT NULL);

-- Retiring the interactive Telegram window must not release its daily slot.
-- Only a snapshot discarded BEFORE sending may be regenerated the same day.
ALTER TABLE outbox ADD COLUMN reminder_on date,
    ADD CONSTRAINT private_reminder CHECK (
        reminder_on IS NULL OR (
            destination > 0 AND topic IS NULL AND notify_client AND
            cover IS NOT DISTINCT FROM 'home' AND keyboard IS NOT NULL AND
            num_nonnulls(ticket,order_id,prompt_service,photo_id,cleanup_id)=0
        )
    );
CREATE UNIQUE INDEX one_payment_reminder_per_day
    ON outbox(destination,reminder_on)
    WHERE reminder_on IS NOT NULL AND failed IS DISTINCT FROM 'ReminderStale';
