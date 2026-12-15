"""Manual purchase requests. Fulfilment is recorded only by a staff decision."""

from psycopg.errors import UniqueViolation

import people
import shop_views
import views
from storage import queue, row, rows


class AlreadyRequested(Exception):
    """The existing pending order must not silently absorb a new tariff."""


async def current(db, uid):
    """The subscription limit is independent for each service."""
    entries = await rows(
        db,
        """SELECT DISTINCT ON (service) id,service,state,expires_at FROM order_access
           WHERE client=%s AND blocks_purchase
           ORDER BY service,expires_at DESC NULLS FIRST,id DESC""",
        uid,
    )
    return {entry["service"]: entry for entry in entries}


async def request(db, cfg, uid, plan, *, grouped=False):
    service = plan["service"]
    try:
        order = await row(
            db,
            """INSERT INTO orders(client,service) VALUES(%s,%s)
            ON CONFLICT(client,service) WHERE state='requested' AND NOT archived
            DO NOTHING RETURNING id,client,service""",
            uid,
            service,
        )
    except UniqueViolation as exc:
        if exc.diag.constraint_name != "customer_subscription_active":
            raise
        raise AlreadyRequested from exc
    if not order:
        raise AlreadyRequested
    oid = order["id"]
    await db.execute(
        "INSERT INTO order_tariffs(order_id,tariff_id,version) VALUES(%s,%s,%s)",
        (oid, plan["tariff_id"], plan["version"]),
    )
    await card(db, cfg, order, plan)
    if grouped:
        return oid
    if service == "chatgpt":
        text = shop_views.CHATGPT_ACCEPTED_TEXT
    else:
        text = (
            f"{cfg.names[service]} · {shop_views.ORDER_ACCEPTED}\n"
            f"{shop_views.label(plan)}\n\n"
            "Деньги не списаны. Сотрудник напишет вам здесь.\n\n"
            "Есть вопрос? Ответьте на это сообщение. Не отправляйте пароли и коды."
        )
    await queue(
        db,
        uid,
        text,
        views.purchase(service, oid),
        cover=service,
        order=oid,
    )


async def grouped_receipt(db, cfg, uid, purchases):
    lines = ["Заказы приняты"]
    buttons = []
    for item, oid in purchases:
        name = cfg.names[item["service"]]
        lines.append(f"{name} · {shop_views.label(item)}")
        buttons.append((f"Открыть заказ · {name}", f"receipt:{oid}"))
    lines.append("Деньги не списаны. Выберите заказ, чтобы задать вопрос.")
    buttons.extend([("Мои заказы", "orders"), ("Разделы", "home")])
    await queue(db, uid, "\n\n".join(lines), buttons, cover="home")


async def card(db, cfg, order, plan):
    oid, service = order["id"], order["service"]
    await queue(
        db,
        cfg.group,
        f"{await people.label(db, order['client'])} · Заказ · {cfg.names[service]}\n"
        f"{shop_views.label(plan)}\n\nНапишите покупателю, чтобы согласовать детали. "
        "Подтвердите выдачу только после передачи заказа.",
        views.review_order(oid),
        topic=cfg.topics[service],
        order=oid,
    )


async def resolve(db, cfg, uid, oid, action, topic):
    order = await row(
        db, "SELECT * FROM order_access WHERE id=%s AND state='requested'", oid
    )
    if not order:
        return "Заказ уже обработан или не найден"
    service = order["service"]
    if topic is None:
        if order["client"] != uid or action != f"cancel:{oid}":
            return "Нет доступа"
    elif topic != cfg.topics[service] or uid not in cfg.agents:
        return "Нет доступа"
    if action == f"fulfil:{oid}":
        state, label = "fulfilled", "отмечен сотрудником как выполненный"
    elif action == f"cancel:{oid}":
        state, label = "cancelled", "отменён"
    else:
        return "Неверная кнопка"
    changed = await db.execute(
        """UPDATE orders SET state=%s,resolved_at=CURRENT_TIMESTAMP,
        resolved_by=%s WHERE id=%s AND state='requested' AND NOT archived""",
        (state, uid, oid),
    )
    if not changed.rowcount:
        return "Заказ уже обработан"
    text = f"{cfg.names[service]} · Заказ отменён. Можно выбрать новый тариф."
    if state == "fulfilled":
        access = await row(db, "SELECT expires_at FROM order_access WHERE id=%s", oid)
        text = f"{cfg.names[service]} · Заказ выдан."
        if access["expires_at"]:
            text = shop_views.subscription(cfg, service, access["expires_at"])
    await queue(
        db,
        order["client"],
        text,
        views.purchase(service),
        cover=service,
        notify_client=topic is not None,
        order=oid,
    )
    client = await people.label(db, order["client"])
    actor = "клиент" if topic is None else await people.label(db, uid)
    await queue(
        db,
        cfg.group,
        f"{client} · {cfg.names[service]}\nЗаказ {label}. Действие выполнил {actor}.",
        [("Разрешить отсрочку", "defer")] if state == "fulfilled" else None,
        topic=cfg.topics[service],
        order=oid,
    )
    return "Статус заказа обновлён"
