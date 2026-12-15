"""News API on a throwaway PostgreSQL schema. Publishing stops at the queue."""

import asyncio
from uuid import uuid4

import pytest

from test_admin import sign_in

pytest_plugins = ("test_admin",)

pytestmark = pytest.mark.asyncio
BASE = "/api/news"


def draft():
    return {
        "title": " Новость ",
        "body": " Привет!\nСледующая строка. ",
        "request_id": str(uuid4()),
    }


async def create(client):
    response = await client.post(BASE, json=draft())
    assert response.status_code == 201, response.text
    return response.json()


async def test_auth_csrf_and_limits(site):
    client, _db, pw = site
    assert (await client.get(BASE)).status_code == 401
    assert (await client.post(BASE, json=draft())).status_code == 401
    await sign_in(client, pw)
    assert (
        await client.post(BASE, json=draft(), headers={"X-CSRF-Token": ""})
    ).status_code == 403
    assert (
        await client.post(BASE, json={**draft(), "channel_id": -2})
    ).status_code == 422
    for field, invalid in (
        ("title", "  "),
        ("title", "t" * 121),
        ("title", "a\nb"),
        ("body", "a\x00b"),
        ("body", "b" * 3601),
    ):
        assert (
            await client.post(BASE, json={**draft(), field: invalid})
        ).status_code == 422
    big = {**draft(), "body": "📣" * 3600}
    response = await client.post(BASE, json=big)
    assert response.status_code == 201, response.text
    assert response.json()["body"] == big["body"]
    path = f"{BASE}/{response.json()['id']}"
    updated = await client.put(
        path, json={"title": "👋", "body": big["body"], "version": 1}
    )
    assert updated.status_code == 200
    assert (
        await client.post(BASE, json={**draft(), "body": "x" * 33000})
    ).status_code == 413
    assert (await client.post("/api/bills", json=big)).status_code == 413


async def test_draft_idempotency_versions_and_listing(site):
    client, _db, pw = site
    await sign_in(client, pw)
    data = draft()
    posts = await asyncio.gather(*(client.post(BASE, json=data) for _ in range(2)))
    assert all(r.status_code == 201 for r in posts)
    assert posts[0].json() == posts[1].json()
    assert (await client.post(BASE, json={**data, "title": "other"})).status_code == 409
    post = posts[0].json()
    assert post["title"] == "Новость" and post["body"] == data["body"].strip()
    assert post["author"] == "operator" and post["state"] == "draft"
    assert set(post) == {
        "id",
        "title",
        "body",
        "version",
        "state",
        "author",
        "updated_at",
        "published_at",
        "link",
        "error",
    }
    path = f"{BASE}/{post['id']}"
    edits = await asyncio.gather(
        *(
            client.put(
                path, json={"title": title, "body": "body", "version": post["version"]}
            )
            for title in ("a", "b")
        )
    )
    assert sorted(r.status_code for r in edits) == [200, 409]
    latest = await create(client)
    first = (await client.get(BASE + "?limit=1")).json()
    assert first["total"] == 2 and first["items"][0]["id"] == latest["id"]
    assert set(first["settings"]) == {
        "version",
        "bot_username",
        "channel_title",
        "discussion_title",
        "connecting",
        "can_publish",
        "comments_enabled",
        "reactions_enabled",
        "issue",
    }
    second = (await client.get(BASE + "?limit=1&page=2")).json()
    assert second["items"][0]["id"] == post["id"] and second["items"][0]["version"] == 2
    assert (await client.get(BASE + "?limit=1&page=3")).json()["items"] == []


async def test_native_channel_status_read_only(site):
    client, db, pw = site
    await sign_in(client, pw)
    settings = (await client.get(BASE)).json()["settings"]
    assert settings["reactions_enabled"] is None and not settings["comments_enabled"]
    db.execute("""UPDATE news_settings SET channel_id=-100123,channel_title='Channel',
        bot_id=99,bot_username='test_bot',discussion_id=-100124,
        reactions_enabled=true,version=version+1 WHERE id=1""")
    settings = (await client.get(BASE)).json()["settings"]
    assert settings["comments_enabled"] and settings["reactions_enabled"]
    assert settings["can_publish"] and settings["discussion_title"] is None
    assert (
        await client.put(BASE + "/welcome", json={"welcome_enabled": True})
    ).status_code in (404, 422)
    assert (await client.get(BASE)).json()["settings"] == settings


async def test_publish_snapshot_and_failed_reset(site):
    client, db, pw = site
    await sign_in(client, pw)
    post = await create(client)
    path = f"{BASE}/{post['id']}"
    settings = (await client.get(BASE)).json()["settings"]
    assert not settings["can_publish"]
    confirm = {"version": post["version"], "settings_version": settings["version"]}
    assert (await client.post(path + "/publish", json=confirm)).status_code == 409
    db.execute("""UPDATE news_settings SET channel_id=-100123,channel_title='Channel',
        bot_id=99,bot_username='test_bot',version=version+1 WHERE id=1""")
    assert (await client.post(path + "/publish", json=confirm)).status_code == 409
    settings = (await client.get(BASE)).json()["settings"]
    assert settings["can_publish"]
    confirm["settings_version"] = settings["version"]
    queued = await asyncio.gather(
        *(client.post(path + "/publish", json=confirm) for _ in range(2))
    )
    assert sorted(r.status_code for r in queued) == [200, 409]
    current = next(r.json() for r in queued if r.status_code == 200)
    assert current["state"] == "queued"
    db.execute(
        "UPDATE news_settings SET channel_id=-100321,version=version+1 WHERE id=1"
    )
    assert db.execute("""SELECT p.channel_id,p.bot_id,a.username FROM news_posts p
        JOIN admins a ON a.id=p.publisher_id""").fetchone() == (-100123, 99, "operator")
    edit = {"title": "Изменение", "body": "Текст", "version": current["version"]}
    assert (await client.put(path, json=edit)).status_code == 409
    db.execute("UPDATE news_posts SET state='failed',error='Ошибка отправки'")
    edited = await client.put(path, json=edit)
    assert edited.status_code == 200, edited.text
    assert edited.json()["state"] == "draft" and edited.json()["error"] is None
    assert db.execute(
        "SELECT channel_id,bot_id,publisher_id FROM news_posts"
    ).fetchone() == (None, None, None)


async def test_pending_connection_does_not_allow_publishing(site):
    client, db, pw = site
    await sign_in(client, pw)
    db.execute("""UPDATE news_settings SET channel_id=-100123, channel_title='Channel',
        bot_id=99,bot_username='test_bot',connection='waiting_for_channel'""")
    post = await create(client)
    settings = (await client.get(BASE)).json()["settings"]
    assert settings["connecting"] and not settings["can_publish"]
    response = await client.post(
        f"{BASE}/{post['id']}/publish",
        json={"version": post["version"], "settings_version": settings["version"]},
    )
    assert response.status_code == 409
    assert db.execute("SELECT state FROM news_posts").fetchone() == ("draft",)
