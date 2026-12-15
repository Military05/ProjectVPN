"""A disposable channel backed exclusively by the Family stand's news queue."""

import asyncio
from html import escape

from broadcast import finish_post, take_post
from storage import row

CHANNEL = -8_000_000_000_001_400
HANDLE = "family_local_preview"
BUTTON = "stand:news"


def prepare(owner, bot_id):
    # The normal sender is never started. The Telegram URL is intercepted in capture().
    owner.execute(
        """UPDATE news_settings SET bot_id=%s, bot_username='family_stand_bot',
              channel_id=%s, channel_title='Учебная лента на Mac',
              channel_username=%s, version=version+1
           WHERE id=1 AND channel_id IS NULL""",
        (bot_id, CHANNEL, HANDLE),
    )


async def consume(store, bot_id):
    while True:
        async with store.transaction() as db:
            post = await take_post(db)
        if not post:
            await asyncio.sleep(1)
            continue
        if not (
            post["channel_id"] == post["current_channel"] == CHANNEL
            and post["bot_id"] == post["current_bot"] == bot_id
        ):
            await finish_post(store, post, "failed", error="Только учебная лента.")
            continue
        await finish_post(store, post, "published", sent_id=post["id"])


async def latest(store):
    async with store.transaction() as db:
        post = await row(
            db,
            """SELECT title,body FROM news_posts WHERE state='published' AND channel_id=%s
               ORDER BY published_at DESC,id DESC LIMIT 1""",
            CHANNEL,
        )
    text = (
        f"{escape(post['title'])}\n\n{escape(post['body'])}"
        if post
        else "Здесь появится последняя новость из панели Family. Черновики видны только сотруднику."
    )
    return {
        "text": "Новости Family · только на этом Mac\n\n" + text,
        "rows": [[("Обновить", BUTTON), ("‹ В Family", "stand:menu")]],
    }
