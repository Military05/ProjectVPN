-- Optional Telegram profile attribute. NULL means not supplied by Telegram.
ALTER TABLE users ADD COLUMN added_to_attachment_menu boolean;
