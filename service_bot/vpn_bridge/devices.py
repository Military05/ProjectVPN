"""Private device help. Callback values are fixed choices, never profile data."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from . import views

ISSUE = ("Не получается", "ui2:issue")
INSTALL = ("Установить Hiddify", "ui2:download")
MANUAL = ("Справка Hiddify", "ui2:manual")
URLS = {
    INSTALL[1]: "https://hiddify.com/",
    MANUAL[1]: "https://hiddify.com/app/How-to-use-Hiddify-app/",
}
GENERAL = {"payment": "Оплата", "term": "Срок подписки", "refund": "Возврат"}
PRIVATE = {"key": "Ключ и QR-код", "traffic": "Трафик"}
WARNING = "Не отправляйте ключ, QR-код, пароли и банковские данные."


@lru_cache(maxsize=1)
def catalog():
    # Build copies the canonical catalog beside this module for the isolated jail.
    here = Path(__file__).resolve()
    src = here.with_name("connection_guide.json")
    if not src.is_file():
        src = here.parents[2] / "src/shop_bot/apps/bot/connection_guide.json"
    data = json.loads(src.read_text(encoding="utf-8"))
    if (
        data["application"] != "Hiddify"
        or data["download"] != URLS[INSTALL[1]]
        or data["manual"] != URLS[MANUAL[1]]
        or not data["platforms"]
        or not data["stages"]
    ):
        raise ValueError("Invalid VPN guide")
    return data


def topics(is_private):
    return {**(PRIVATE if is_private else GENERAL), "other": "Другое"}


def support_menu(ticket, is_private):
    tid = ticket["id"] if ticket else None
    intro = (
        f"Открыта заявка №{tid}. Продолжайте диалог здесь."
        if tid
        else "Можно обратиться без заказа."
    )
    text = (
        f"{intro}\n\nВыберите тему или сразу напишите вопрос. Можно приложить фото, "
        f"скрыв личные данные.\n{WARNING}"
    )
    buttons = [("Подключение", "ui2:issue")]
    buttons.extend((title, "ui2:topic:" + code) for code, title in topics(is_private).items())
    if tid:
        buttons.insert(0, (f"Продолжить №{tid}", f"resume:{tid}"))
        buttons.append(("Закрыть заявку", f"close:{tid}"))
    return text, [*buttons, views.CABINET, views.HOME]


def picker(issue=False):
    route = "issue" if issue else "guide"
    buttons = [
        (device["name"], f"ui2:{route}:{key}") for key, device in catalog()["platforms"].items()
    ]
    text = "На каком устройстве возникла проблема?" if issue else "На каком устройстве нужен VPN?"
    if not issue:
        text += "\n\nВыберите систему, на которой будете подключаться. Выдача ключа доступна только в личном чате."
    buttons += [views.HELP if issue else ISSUE, views.CABINET, views.HOME]
    return text, buttons


def guide(device_id, device, artifacts):
    mobile = device["camera"]
    title = device["name"]
    # The training group has no real profiles. Never offer an export there.
    if artifacts:
        acquire = "Нажмите «Получить ключ» → «Скопировать ключ»."
        second = (
            "Можно открыть «Показать QR-код» на другом экране и отсканировать его через «+» → QR code."
            if mobile
            else f"Если бот открыт на телефоне, войдите в этот же личный чат на компьютере с {title}. Не пересылайте ключ."
        )
    else:
        acquire = "В учебной версии ключи не выдаются. Для настройки потребуется личный ключ."
        second = (
            "На телефоне можно сканировать QR с другого экрана через «+» → QR code."
            if mobile
            else ""
        )
    steps = [
        f"{title} · Hiddify",
        "1. " + device["install"],
        f"2. {acquire} В Hiddify выберите «+» → Clipboard, чтобы добавить ключ из буфера обмена.",
        second,
        f"3. Выберите профиль и нажмите кнопку подключения. {device['permission']}",
        "4. Дождитесь Connected и откройте знакомый сайт. При замене ключа сначала импортируйте и проверьте новый профиль, затем удалите старый.",
    ]
    buttons = [INSTALL]
    if artifacts:
        buttons.append(("Получить ключ", "ui2:key"))
        if mobile:
            buttons.append(("Показать QR-код", "ui2:qr"))
    buttons += [
        ("Не получается", f"ui2:issue:{device_id}"),
        MANUAL,
        ("Другие устройства", "ui2:guide"),
        views.CABINET,
        views.HOME,
    ]
    return "\n\n".join(x for x in steps if x), buttons


def description(key, is_private):
    """Build the exact text to show and send. Never accept arbitrary callback text."""
    if ":" not in key:
        name = topics(is_private).get(key)
        return f"VPN · {name}" if name else None
    device_id, _, error_id = key.partition(":")
    device = catalog()["platforms"].get(device_id)
    stage = catalog()["stages"].get(error_id)
    if device and stage:
        return f"VPN · Подключение\nУстройство · {device['name']}\nЭтап · {stage['name']}"
    return None


def preview(code, is_private):
    body = description(code, is_private)
    if not body:
        return None
    if ":" in code:
        device_id, stage = code.split(":")
        hint = catalog()["stages"][stage]["hint"] + "\n\n"
        back = ("Изменить этап", "ui2:issue:" + device_id)
    else:
        hint = ""
        back = views.HELP
    return (
        (
            f"{hint}В поддержку уйдёт сообщение\n\n{body}\n\n"
            f"Детали можно добавить после отправки. {WARNING}"
        ),
        [("Отправить в поддержку", "ui2:send:" + code), back, views.CABINET, views.HOME],
    )


def page(action, is_private, *, artifacts=None):
    if action == "ui2:guide":
        return picker()
    if action == "ui2:issue":
        return picker(True)
    if action.startswith("ui2:topic:"):
        return preview(action.removeprefix("ui2:topic:"), is_private)
    if not action.startswith(("ui2:guide:", "ui2:issue:")):
        return None
    _, route, code = action.split(":", 2)
    if ":" in code:
        return preview(code, is_private) if route == "issue" else None
    platform = catalog()["platforms"].get(code)
    if not platform:
        return None
    if route == "guide":
        return guide(code, platform, is_private if artifacts is None else artifacts)
    buttons = [
        (stage["name"], f"ui2:issue:{code}:{key}") for key, stage in catalog()["stages"].items()
    ]
    return (
        f"{platform['name']} · На каком этапе нужна помощь?\n\nСначала покажем подсказку и черновик обращения.",
        [
            *buttons,
            ("К инструкции", "ui2:guide:" + code),
            ("Другое устройство", "ui2:issue"),
            views.CABINET,
            views.HOME,
        ],
    )
