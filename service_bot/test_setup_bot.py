from types import SimpleNamespace

from dotenv import dotenv_values

from setup_bot import commands, discover, save


def message(text, topic, uid=100, group=-99):
    return SimpleNamespace(
        message=SimpleNamespace(
            text=text,
            chat=SimpleNamespace(id=group, is_forum=True),
            is_topic_message=True,
            message_thread_id=topic,
            from_user=SimpleNamespace(id=uid, is_bot=False),
            sender_chat=None,
        )
    )


def test_discovery():
    texts = list(commands("abcd"))
    updates = [message(text, i + 1) for i, text in enumerate(texts)]
    assert discover(updates, "abcd") == (
        -99,
        100,
        {"claude": 1, "chatgpt": 2, "vpn": 3},
    )
    assert not discover(updates, "other")
    for extra in [
        message(texts[2], 2),
        message(texts[2], 3, uid=900),
        message(texts[2], 3, group=-3),
    ]:
        assert not discover(updates[:2] + [extra], "abcd")


def test_save_permissions(tmp_path):
    path = tmp_path / ".env"
    path.write_text("DATABASE_URL='local'\nBOT_TOKEN=\n")
    save(path, {"BOT_TOKEN": "test"})
    save(path, {"STAFF_IDS": 100})
    assert dotenv_values(path) == {
        "DATABASE_URL": "local",
        "BOT_TOKEN": "test",
        "STAFF_IDS": "100",
    }
    assert path.stat().st_mode & 0o777 == 0o600
