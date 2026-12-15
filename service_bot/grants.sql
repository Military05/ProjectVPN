-- Run as migration owner in a dedicated database with these two existing login roles.
REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO svc_panel, svc_bot;
GRANT SELECT ON services,users,selection,tickets,assignments,messages,orders,
    processed,outbox,installation,forum_topics TO svc_bot;
GRANT INSERT ON users,selection,tickets,assignments,messages,orders,
    processed,outbox,installation,forum_topics TO svc_bot;
GRANT DELETE ON selection TO svc_bot;
GRANT UPDATE(username,first_name,last_name,updated_at,language_code,is_premium,added_to_attachment_menu) ON users TO svc_bot;
GRANT UPDATE(service,mode) ON selection TO svc_bot;
GRANT UPDATE(closed_at,closed_by) ON tickets TO svc_bot;
GRANT UPDATE(ended_at) ON assignments TO svc_bot;
GRANT UPDATE(state,resolved_at,resolved_by) ON orders TO svc_bot;
GRANT UPDATE(sent_id,retired_sent_id,failed,attempts,due) ON outbox TO svc_bot;

GRANT SELECT ON users,admins,bills,bill_versions,current_bills TO svc_panel;
GRANT INSERT (manual_user,manual_service,manual_created_at,request_id) ON bills TO svc_panel;
GRANT INSERT (bill_id,version,admin_id,due_on,promised_on,paid_on) ON bill_versions TO svc_panel;
GRANT SELECT,INSERT,DELETE,UPDATE ON admin_sessions,login_windows TO svc_panel;
GRANT SELECT, INSERT, UPDATE(decided_by,decision) ON group_drafts TO svc_bot;

GRANT SELECT ON news_settings, news_posts TO svc_bot, svc_panel;
-- SELECT FOR SHARE requires UPDATE on at least one column. The trigger
-- always sets changed_at itself. The panel cannot change the destination or version.
REVOKE UPDATE (version) ON news_settings FROM svc_panel;
GRANT UPDATE (changed_at) ON news_settings TO svc_panel;
GRANT INSERT (request_id,author_id,title,body) ON news_posts TO svc_panel;
GRANT UPDATE (title,body,version,state,updated_at,channel_id,bot_id,publisher_id,error,due)
    ON news_posts TO svc_panel;
GRANT UPDATE (version,state,updated_at,published_at,link,error,sent_id,due)
    ON news_posts TO svc_bot;

-- The bot may refresh metadata, never choose a channel or rewrite a draft.
GRANT UPDATE (connection,channel_username,channel_title,discussion_id,discussion_title,
              issue,version,reactions_enabled) ON news_settings TO svc_bot;

-- Tariff history is append-only. The bot may select a revision but cannot set a price.
GRANT SELECT ON tariffs,tariff_versions,current_tariffs,order_tariffs TO svc_panel;
GRANT INSERT(service,request_id) ON tariffs TO svc_panel;
GRANT INSERT(tariff_id,version,title,description,duration_months,price_minor,currency,active,admin_id)
    ON tariff_versions TO svc_panel;
GRANT SELECT(id,service,version,title,description,duration_months,price_minor,currency,active)
    ON current_tariffs TO svc_bot;
GRANT SELECT(tariff_id,version,title,description,duration_months,price_minor,currency)
    ON tariff_versions TO svc_bot;
GRANT SELECT, INSERT(order_id,tariff_id,version) ON order_tariffs TO svc_bot;
GRANT SELECT, DELETE, INSERT(client,tariff_id,version) ON cart_items TO svc_bot;
GRANT SELECT ON order_payments TO svc_bot;

-- Finance stays in the panel. The bot retains its existing order_payments view.
GRANT SELECT ON finance_operations,bill_quotes,finance_entries,finance_voids,
    finance_balances,finance_history TO svc_panel;
GRANT INSERT(request_id,request_hash,admin_id,day,note) ON finance_operations TO svc_panel;
GRANT INSERT(operation_id,bill_id,amount_minor,currency) ON bill_quotes TO svc_panel;
GRANT INSERT(operation_id,kind,amount_minor,bill_id,prior_version,expense_currency,expense_service)
    ON finance_entries TO svc_panel;
GRANT INSERT(operation_id,admin_id) ON finance_voids TO svc_panel;

-- No direct bot permissions on billing tables. Changes use a single-purpose function.
GRANT EXECUTE ON FUNCTION customer_payments(bigint,bigint,bigint) TO svc_bot;
GRANT EXECUTE ON FUNCTION promise_payment(bigint,bigint,integer,date,bigint,text) TO svc_bot;

-- The panel can review all revisions and append a delete/restore event.
GRANT SELECT ON bill_register,bill_ledger TO svc_panel;
GRANT INSERT(visibility_action) ON bill_versions TO svc_panel;

-- The bot may request an order but cannot insert one as already fulfilled.
REVOKE INSERT ON orders FROM svc_bot;
GRANT INSERT(client,service) ON orders TO svc_bot;
GRANT SELECT ON order_access TO svc_bot;

GRANT UPDATE(window_started_at) ON outbox TO svc_bot;
GRANT SELECT, INSERT(entry,incoming), UPDATE(attempts,due), DELETE ON window_cleanup TO svc_bot;

-- An approval belongs to a delivered staff card and a single revision.
GRANT SELECT, INSERT(bill_id,revision,preview), UPDATE(decision,decided_by,decided_at)
    ON payment_requests TO svc_bot;
GRANT SELECT ON payment_request_targets TO svc_bot;

-- No permission to archive orders or create refresh jobs from Telegram.
GRANT SELECT, DELETE ON order_window_refresh TO svc_bot;
GRANT SELECT ON order_window_targets TO svc_bot;


-- The panel never sees Telegram message identifiers or writes the queue.
GRANT SELECT, INSERT(entry), UPDATE(attempts,due,result) ON staff_cleanup TO svc_bot;
GRANT SELECT, DELETE ON staff_order_restore TO svc_bot;
GRANT SELECT ON expired_staff_history TO svc_bot;

-- Private calendar grants and staff inbox controls are isolated from the panel.
GRANT INSERT(origin,calendar_entry,decision,decided_by,decided_at), UPDATE(origin,calendar_entry)
    ON payment_requests TO svc_bot;
GRANT SELECT, UPDATE(waiting,unanswered_since) ON support_status TO svc_bot;
GRANT SELECT, INSERT, UPDATE, DELETE ON support_reminders TO svc_bot;
GRANT SELECT ON staff_work_cards TO svc_bot;
GRANT SELECT, INSERT, UPDATE, DELETE ON staff_card_edits TO svc_bot;
GRANT SELECT ON payment_reminder_targets TO svc_bot;

-- Confirmations calculate the amount again and can enqueue only a fixed receipt.
GRANT SELECT ON shift_open_bills TO svc_bot, svc_panel;
GRANT SELECT ON shift_notice_status TO svc_bot;
GRANT SELECT ON shift_history TO svc_panel;
GRANT EXECUTE ON FUNCTION preview_payment_shift(bigint,integer,date,boolean,text) TO svc_bot,svc_panel;
GRANT EXECUTE ON FUNCTION confirm_payment_shift(bigint,integer,date,boolean,text,bigint,jsonb) TO svc_bot,svc_panel;

GRANT SELECT, INSERT ON billing_series,series_bills TO svc_panel;
GRANT UPDATE(stopped_at) ON billing_series TO svc_panel;
GRANT SELECT ON installment_status,collection_dates,installment_balances TO svc_bot,svc_panel;
GRANT SELECT,INSERT(bill_id,revision,preview) ON installment_requests TO svc_bot;
GRANT SELECT,INSERT,UPDATE,DELETE ON installment_drafts TO svc_bot;
GRANT EXECUTE ON FUNCTION issue_monthly_bills(text) TO svc_bot;
GRANT EXECUTE ON FUNCTION decide_installments(bigint,integer,bigint,jsonb,text) TO svc_bot,svc_panel;
GRANT SELECT ON billing_lock_keys TO svc_panel,svc_bot;

GRANT SELECT, INSERT, UPDATE, DELETE ON cycle_drafts TO svc_bot;
GRANT SELECT ON open_cycle_invoices TO svc_bot;
GRANT EXECUTE ON FUNCTION enrollment_conflict(bigint,text,date,jsonb) TO svc_bot,svc_panel;
GRANT EXECUTE ON FUNCTION enroll_from_bot(bigint,uuid,bigint,text,date,date,bigint,bigint,jsonb,text) TO svc_bot;
GRANT EXECUTE ON FUNCTION pay_cycle_from_bot(bigint,uuid,bigint,integer,date,bigint,text) TO svc_bot;

GRANT SELECT ON monthly_statement_targets TO svc_bot;
GRANT EXECUTE ON FUNCTION customer_monthly_statements(bigint,date) TO svc_bot;

-- The integration may enqueue an intent, never change its owner, price tag or original key.
GRANT SELECT, INSERT(intent_id,client,tariff_id,server_id,confirmed_offer,idempotency_key),
    UPDATE(state,confirmed_at,due,attempts,payment_order_id,failure) ON vpn_intents TO svc_bot;
GRANT SELECT(client,payment_order_id,state,confirmed_at) ON vpn_intents TO svc_panel;

GRANT SELECT, INSERT(ticket,payment_order_id), UPDATE(desired,synced,attempts,due)
    ON vpn_ticket_orders TO svc_bot;
GRANT SELECT ON vpn_cases TO svc_panel,svc_bot;
