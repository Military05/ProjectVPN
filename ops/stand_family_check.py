"""Critical acceptance only, on a fresh instance of the four-buyer Family simulator."""

from __future__ import annotations

import json
import time
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from beta import wait_for
from vault import Unsafe, require


def eventually(condition, label: str, seconds=35):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if result := condition():
            return result
        time.sleep(0.5)
    raise Unsafe(label + "_timeout")


def acceptance(group, command):
    lab = group.lab
    require(
        lab.folder.parent == Path("/tmp").resolve()
        and lab.folder.name.startswith("projectvpn-stand-")
        and lab.env["CUSTOMER_MESSAGES_ENABLED"]
        == lab.env["CAPACITY_NOTIFICATIONS_ENABLED"]
        == "false"
        and lab.env["YOOKASSA_SHOP_ID"] == "stand"
        and urlsplit(lab.url).hostname == "127.0.0.1",
        "temporary_family_stand_required",
    )

    def act(index, action="read", **fields):
        return group.action({"account": index, "action": action, **fields})

    def periods(index):
        return sorted(
            (p for p in act(index)["periods"] if p["is_paid"]), key=lambda p: p["expires_at"]
        )

    def tap(index, label=None, *, callback=None, twice=False):
        rows = act(index)["bot"]["rows"]
        actions = group.session.actions[lab.participants[index]]
        item = next(
            (
                button
                for row in rows
                for button in row
                if (
                    actions.get(button["id"]) == ("callback", callback)
                    if callback is not None
                    else label in button["title"]
                )
            ),
            None,
        )
        require(item, "missing_button_" + (label or "callback"))
        result = act(index, "press", button=item["id"])
        if twice:
            require(act(index, "press", button=item["id"]).get("stale"), "duplicate_press")
        return result["bot"]

    def counts():
        return group.call(lab.participants[0], "counts")

    require([len(periods(i)) for i in range(4)] == [0, 1, 2, 0], "initial_periods")
    login = json.loads((lab.folder / "family-login.json").read_text())
    origin = login.pop("origin")
    require(urlsplit(origin).hostname == "127.0.0.1", "local_panel_required")
    with httpx.Client(
        base_url=origin, trust_env=False, headers={"Origin": origin}, timeout=8
    ) as panel:
        require(panel.get("/api/vpn").status_code == 401, "anonymous_access")
        session = panel.post("/api/login", json=login).raise_for_status().json()
        panel.headers["X-CSRF-Token"] = session["csrf"]
        number = act(1)["shorten_order"]
        require(act(1, "last_minute", order=number)["trial"]["order"] == number, "minute")
        require(act(1, "probe")["probe"] == "connected", "initial_probe")
        print("02 · Последняя минута началась. Доступ подтверждён.", flush=True)

        vpn_home = tap(0, "VPN")
        require(
            vpn_home["text"].startswith("Soter VPN")
            and any(
                [button["title"] for button in row] == ["Моя подписка", "Мой VPN"]
                for row in vpn_home["rows"]
            ),
            "native_vpn_home",
        )
        tap(0, "Выбрать тариф")
        tap(0, "Бета")
        result = tap(0, "Подтвердить", twice=True)
        require("Проверяем, принят" in result["text"], "lost_response_expected")
        eventually(lambda: counts() == {"orders": 0, "linked": 1, "pending": 0}, "reconcile")
        tap(0, "Проверить ещё раз")
        number = act(0)["orders"][0]["payment_order_id"]
        tap(0, "Оплатить", twice=True)
        eventually(lambda: len(periods(0)) == 1 and act(0)["profile"] == "active", "issuance")
        require(act(0, "probe")["probe"] == "connected", "buyer_01")
        require(
            len(act(0)["orders"]) == 1 and periods(0)[0]["payment_order_id"] == number,
            "duplicate_order",
        )
        print(
            "01 · Потеря ответа и повторные нажатия. Один заказ, один период, соединение работает.",
            flush=True,
        )

        tap(2, "VPN")
        tap(2, "Моя подписка")
        require("История периодов" in tap(2, "История периодов")["text"], "periods_screen")
        first, second = periods(2)
        require(first["expires_at"] == second["starts_at"], "continuity")
        act(2, "refund", order=second["payment_order_id"])
        eventually(lambda: periods(2) == [first], "preserve_first")
        require(act(2, "probe")["probe"] == "connected", "buyer_03")
        print("03 · Возврат продления сохранил весь первый период и подключение.", flush=True)

        fourth = act(3)["orders"][0]
        require(fourth["state"] == "refunded" and act(3, "probe")["probe"] == "denied", "buyer_04")
        n = fourth["payment_order_id"]
        bell = eventually(lambda: act(3, "inbox")["notice"], "refund_notice")
        text = act(3, "notice", id=bell["id"])["bot"]["text"]
        require(f"№{n}" in text and "возврат" in bell["body"].lower(), "wrong_notice")
        ticket = tap(3, callback=f"ui2:ask:{n}")["case"]["id"]
        act(3, "order", order=n)
        require(ticket == tap(3, callback=f"ui2:ask:{n}")["case"]["id"], "duplicate_case")
        card = act(3, "message", text="Учебный вопрос о возврате", photo=True)["bot"]
        path = f"/api/vpn/buyers/4/orders/{n}"
        info = panel.get(path).raise_for_status().json()
        require(
            info["ticket"]["id"] == ticket
            and len({op["source"] for op in info["operations"]}) == 2,
            "refund_provenance",
        )
        require(panel.get(f"/api/vpn/buyers/1/orders/{n}").status_code == 404, "foreign_order")
        reply = act(3, "reply", revision=card["case"]["revision"])["bot"]
        require("получено" in reply["text"] and not reply["case"], "reply")
        eventually(lambda: panel.get(path).raise_for_status().json()["ticket"]["synced"], "sync")
        require(not act(3, "inbox")["notice"], "duplicate_notice")
        print(
            "04 · Заказ возвращён. Одна заявка, фото и ответ в Family. Чужой заказ скрыт.",
            flush=True,
        )

        # Only the API child of this test is stopped. Both databases and the Family process stay up.
        api = lab.children["api"]
        api.terminate()
        api.wait(timeout=15)
        act(0, "start")
        require("временно недоступен" in tap(0, "VPN")["text"], "offline_window")
        require("напишите вопрос" in tap(0, "Поддержка")["text"].lower(), "offline_support")
        require(act(0, "message", text="Учебная проверка связи")["bot"]["case"], "offline_message")
        act(0, "message", text="/menu")
        require("Как здорово" in tap(0, "ChatGPT")["text"], "offline_chatgpt")
        act(0, "start")
        require("разработке" in tap(0, "Claude")["text"], "offline_claude")
        require(
            panel.get("/api/vpn").status_code == 503
            and panel.get("/api/session").status_code == 200,
            "offline_panel",
        )
        # Do not submit a post unless the recipient is the local, ephemeral feed.
        config = panel.get("/api/news").raise_for_status().json()["settings"]
        require(config.get("offline") is True and config["bot_username"] is None, "local_news_only")
        draft = (
            panel.post(
                "/api/news",
                json={
                    "title": "Учебная новость",
                    "body": "Проверка на Mac",
                    "request_id": str(uuid4()),
                },
            )
            .raise_for_status()
            .json()
        )
        panel.post(
            f"/api/news/{draft['id']}/publish",
            json={"settings_version": config["version"], "version": draft["version"]},
        ).raise_for_status()
        eventually(
            lambda: (
                panel.get("/api/news").raise_for_status().json()["items"][0]["state"] == "published"
            ),
            "local_news",
        )
        act(0, "start")
        require("Проверка на Mac" in tap(0, "Новости")["text"], "read_news")
        require("Family" in tap(0, "В Family")["text"], "return_home")
        group.maintain_api(command)
        wait_for(
            lab.children["api"], lambda: lab.http.get("/health/ready").is_success, "api_restart"
        )
        lab.alive()
        act(0, "start")
        tap(0, "VPN")
        restored = tap(0, "Мой VPN")["text"]
        require(
            any(status in restored for status in ("VPN активен", "Подписка активна", "ключ сохранён")),
            "restart_dashboard",
        )
        require(not act(3, "inbox")["notice"], "notice_after_restart")
        report = panel.get("/api/vpn").raise_for_status().json()
        require(report["orders"] == 5 and report["cases"] == 1, "group_totals")
        require(
            report["totals"]
            == [
                {
                    "currency": "RUB",
                    "payments": 5,
                    "refunds": 2,
                    "paid_minor": 49500,
                    "refunded_minor": 19800,
                }
            ],
            "payment_totals",
        )
        require(counts() == {"orders": 0, "linked": 1, "pending": 0}, "family_billing")
        print(
            "API · Во время остановки работали меню, новости, поддержка и панель. После запуска дублей нет.",
            flush=True,
        )

        eventually(lambda: not (act(1).get("trial") or {}).get("remaining"), "expiry", 80)
        eventually(lambda: act(1, "probe")["probe"] == "denied", "buyer_02")
        require(act(0, "probe")["probe"] == "connected", "control")
        print(
            "02 · Срок истёк. Доступ закрыт, контрольный покупатель остаётся в сети.",
            flush=True,
        )
        print(
            "Итог · 5 оплат на 495 ₽, 2 возврата на 198 ₽. Заказов VPN в Family.orders — 0.",
            flush=True,
        )
