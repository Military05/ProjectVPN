from datetime import date, timedelta

import pytest

import payment_views as views

TODAY = date(2027, 1, 1)


@pytest.mark.parametrize(
    "offset,expected",
    [
        (-21, "просрочено на 21 день"),
        (-11, "просрочено на 11 дней"),
        (-5, "просрочено на 5 дней"),
        (-2, "просрочено на 2 дня"),
        (-1, "просрочено на 1 день"),
        (0, "сегодня"),
        (1, "завтра"),
        (2, "осталось 2 дня"),
        (5, "осталось 5 дней"),
        (11, "осталось 11 дней"),
        (14, "осталось 14 дней"),
        (21, "остался 21 день"),
        (22, "осталось 22 дня"),
        (111, "осталось 111 дней"),
    ],
)
def test_countdown(offset, expected):
    assert views.countdown(TODAY + timedelta(days=offset), TODAY) == expected


BILL = {
    "id": 17,
    "version": 3,
    "user_id": 46231727,
    "service": "vpn",
    "order_id": 8,
    "due_on": date(2026, 12, 31),
    "promised_on": date(2027, 1, 2),
    "remaining_minor": 124005,
    "currency": "RUB",
}


def test_schedule_preserves_deadlines_and_distinguishes_manual_bills():
    manual = dict(
        BILL,
        id=43,
        order_id=None,
        due_on=None,
        promised_on=None,
        remaining_minor=None,
        currency=None,
    )
    text, buttons = views.schedule({"vpn": "VPN"}, [BILL, manual], TODAY, 2, True)
    assert "VPN · Подписка" in text
    assert "К оплате · 1 240,05 RUB" in text
    assert "Срок оплаты · 31.12.2026 (просрочено на 1 день)" in text
    assert "Обещанная дата · 02.01.2027 (завтра)" in text
    assert "VPN · Начисление" in text
    assert "№" not in text and all("№" not in label for label, _ in buttons)
    assert "Срок оплаты пока не указан" in text
    assert "Сумму уточнит сотрудник" in text
    assert "None" not in text
    assert str(BILL["user_id"]) not in str((text, buttons))
    assert [action for _, action in buttons] == [
        "payinfo:17:3",
        "prequest:17:3",
        "payinfo:43:3",
        "prequest:43:3",
        "payments:1",
        "payments:3",
        "payments:2",
        "home",
    ]


def test_empty_schedule_goes_back_to_sections():
    text, buttons = views.schedule({"vpn": "VPN"}, [], TODAY, 0, False)
    assert "нет неоплаченных" in text
    assert buttons == [("Разделы", "home")]


def test_calendar_skips_past_days_and_marks_today():
    today = date(2026, 12, 30)
    text, buttons = views.calendar_view("VPN", dict(BILL, due_on=None), today, today)
    assert "Декабрь 2026" in text
    assert [label for label, _ in buttons[:7]] == [
        "Пн",
        "Вт",
        "Ср",
        "Чт",
        "Пт",
        "Сб",
        "Вс",
    ]
    assert all(action == "pblank" for _, action in buttons[:7])
    cells = buttons[7:-3]
    assert len(cells) == 5 * 7
    assert cells[4 * 7 + 2] == ("•30", "pday:17:3:20261230")
    assert [data for _, data in cells if data != "pblank"] == [
        "pday:17:3:20261230",
        "pday:17:3:20261231",
    ]
    assert [data for _, data in buttons[-3:]] == [
        "pblank",
        "pmonth:17:3:202701",
        "payments",
    ]


@pytest.mark.parametrize(
    "first, weeks, last",
    [
        (date(2027, 2, 1), 4, 28),
        (date(2028, 2, 1), 5, 29),
        (date(2028, 1, 1), 6, 31),
        (date.max.replace(day=1), 5, 31),
    ],
)
def test_complete_weeks_and_month_navigation(first, weeks, last):
    bill = dict(BILL, id=2**63 - 1, version=2**31 - 1)
    _, buttons = views.calendar_view("VPN", bill, TODAY, first)
    assert len(buttons) == 7 + weeks * 7 + 3
    cells = [data for _, data in buttons if data.startswith("pday:")]
    assert len(cells) == last
    assert cells[-1].endswith(f"{first:%Y%m}{last:02d}")
    assert buttons[-3][1].endswith(f"{first - timedelta(days=1):%Y%m}")
    if first.year == 9999:
        assert buttons[-2][1] == "pblank"
    else:
        assert buttons[-2][1].endswith(f"{first + timedelta(days=last):%Y%m}")
    assert all(1 <= len(data.encode()) <= 64 for _, data in buttons)


def test_confirmation_and_saved_do_not_mutate_or_hide_the_due_date():
    chosen = date(2027, 3, 5)
    review, actions = views.confirm("VPN", BILL, TODAY, chosen)
    assert "05.03.2027" in review
    assert "31.12.2026" in review
    assert "02.01.2027" in review
    assert "Срок оплаты не изменится" in review
    assert [action for _, action in actions] == [
        "psave:17:3:20270305",
        "pmonth:17:3:202703",
        "payments",
        "support:vpn",
    ]
    saved, buttons = views.saved("VPN", BILL, TODAY, chosen)
    assert "05.03.2027" in saved
    assert "31.12.2026" in saved
    assert "02.01.2027" not in saved
    assert BILL["promised_on"] == date(2027, 1, 2)
    assert [action for _, action in buttons] == ["payments", "support:vpn", "home"]


@pytest.mark.parametrize(
    "month", [date(2027, 2, 1), date(2028, 2, 1), date(2028, 1, 1)]
)
def test_calendar_telegram_layout_is_seven_days_wide(month):
    from delivery import markup

    _, buttons = views.calendar_view("VPN", BILL, TODAY, month)
    keyboard = markup(buttons).inline_keyboard
    assert [b.text for b in keyboard[0]] == list(views.WEEKDAYS)
    assert all(len(week) == 7 for week in keyboard[:-2])
    assert len(keyboard[-2]) == 2 and len(keyboard[-1]) == 1
    assert keyboard[-1][0].callback_data == "payments"


@pytest.mark.parametrize(
    "action",
    [
        "psave:1:3:20270229",
        "pday:1:3:2027030",
        "pmonth:1:3:202713",
        "promise:2:1:20270101",
        "promise:0:1",
        "psave:9223372036854775808:4:20270101",
        "pday:1:2147483648:20270201",
        "psave:1:3",
        "psave:1:3:20270101:1",
    ],
)
def test_invalid_button_never_becomes_a_date(action):
    from payment_promises import parse_action

    assert parse_action(action, TODAY) is None
