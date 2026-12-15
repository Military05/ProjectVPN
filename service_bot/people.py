"""Telegram names are presentation only. Routing always uses internal IDs."""

import views
from storage import row


async def label(db, uid):
    profile = await row(db, "SELECT username,first_name FROM users WHERE id=%s", uid)
    return views.person(profile)
