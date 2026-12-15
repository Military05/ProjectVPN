"""Button layout and callback contracts. No SDK, SQL or network calls."""


def sections(names):
    return [
        (f"🐰 {names['chatgpt']}", "menu:chatgpt"),
        (f"🦊 {names['claude']}", "menu:claude"),
        (f"🛡 {names['vpn']}", "menu:vpn"),
        ("Корзина", "cart"),
        ("Мои заказы", "orders"),
        ("Мои платежи", "payments"),
        ("Новости Family", "news"),
    ]


def conversation(tid):
    return [
        ("Продолжить диалог", f"resume:{tid}"),
        ("Закрыть заявку", f"close:{tid}"),
        ("Разделы", "home"),
    ]


def person(profile):
    if not profile:
        return "Без имени"
    if profile["username"]:
        return "@" + profile["username"]
    return " ".join((profile["first_name"] or "").split())[:36] or "Без имени"


def assignment(tid, agent, *, waiting=False):
    buttons = [
        ("Ответить", f"respond:{tid}"),
        ("Шаблоны", "quick"),
        ("Разрешить отсрочку", "defer"),
        ("Вернуть в работу", "work") if waiting else ("Ждём клиента", "wait"),
        ("История", f"thread:{tid}"),
    ]
    if agent:
        buttons.extend([("Закрыть", f"finish:{tid}"), ("Освободить", f"release:{tid}")])
    else:
        buttons.append(("Взять", f"take:{tid}"))
    return buttons


def purchase(service, oid=None):
    buttons = [
        ("Поддержка", f"support:{service}"),
        ("Мои заказы", "orders"),
        ("Разделы", "home"),
    ]
    if oid is not None:
        buttons.insert(0, ("Отменить заказ", f"cancel:{oid}"))
    return buttons


def review_order(oid):
    return [
        ("Написать покупателю", f"contact:{oid}"),
        ("Разрешить отсрочку", "defer"),
        ("Подтвердить выдачу", f"fulfil:{oid}"),
        ("Отменить заказ", f"cancel:{oid}"),
    ]
