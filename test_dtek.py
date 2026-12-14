"""python test_dtek.py"""
from datetime import date, datetime

from dtek import (KYIV, banner_changes, clock, diff, dur, outages, parse_banner,
                  parse_days, ranges, status)

# Розбір: 1797199200 = 14.12.2026 00:00 за Києвом
hours = {str(h): "yes" for h in range(1, 25)} | {"1": "no", "10": "second", "11": "no", "14": "first", "20": "maybe"}
days = parse_days({"fact": {"data": {"1797199200": {"GPV1.1": hours}}}}, "GPV1.1")
d = date(2026, 12, 14)
assert list(days) == [d] and len(days[d]) == 48
assert ranges(outages(days[d])) == "00:00–01:00, 09:30–11:00, 13:00–13:30, 19:00–20:00"
assert parse_days({"fact": {"data": []}}, "GPV1.1") == {}
assert clock(48) == "24:00" and dur(3) == "1 год 30 хв" and dur(1) == "30 хв" and dur(0) == "0 хв"

# Зміни
assert diff("1100", "1001") == ([(3, 4)], [(1, 2)])

# Статус, зокрема через північ
now = lambda h, m: datetime(2026, 12, 14, h, m, tzinfo=KYIV)
two = {d: "1" * 40 + "0" * 8, date(2026, 12, 15): "0" * 6 + "1" * 42}
assert status(two, now(10, 5)) == (True, datetime(2026, 12, 14, 20, 0))
assert status(two, now(23, 59)) == (False, datetime(2026, 12, 15, 3, 0))
assert status({d: "1" * 48}, now(5, 0)) == (True, None)
assert status({}, now(5, 0)) is None

# Оголошення: справжні тексти з сайтів ДТЕК і варіанти скасування
STAB = "За наказом НЕК Укренерго сьогодні діють стабілізаційні відключення електроенергії."
kinds = lambda t: [(n.kind, n.cancelled, n.local) for n in parse_banner(t)]
assert kinds(STAB) == [("stabil", False, True)]
assert kinds(STAB + "\nБудь ласка, розумно споживайте електроенергію — це допоможе зменшити навантаження "
             "на мережу та уникнути екстрених відключень.") == [("stabil", False, True)]
assert kinds(STAB + "\nВ частині Бучанського району застосовуються екстрені відключення.") == [
    ("stabil", False, True), ("emergency", False, False)]
assert kinds("В Одеській області та Подільському районі застосовано екстрені відключення, "
             "графіки погодинних відключень не застосовуються.") == [("emergency", False, True)]
assert kinds("Екстрені відключення скасовано, повертаємось до графіків.") == [("emergency", True, True)]
assert kinds("Стабілізаційні відключення сьогодні не застосовуються.") == [("stabil", True, True)]
assert kinds("") == kinds(None) == []

# Нова дата чи ремонт в Одесі — не новина; поява екстрених — новина
REPAIR = "\n15 грудня з 08:00 до 18:00 для проведення планових ремонтів у частині Одеси буде відсутнє світло."
assert banner_changes(STAB, STAB + REPAIR) == ([], [])
assert banner_changes("14.12 діють стабілізаційні відключення.", "15.12 діють стабілізаційні відключення.") == ([], [])
new, gone = banner_changes(STAB, "Застосовано екстрені відключення.")
assert [n.kind for n in new] == ["emergency"] and [n.kind for n in gone] == ["stabil"]

# Тиждень: відключення через північ — одне, порівняння лише за спільними днями
from datetime import timedelta

from render import week_stats

mon = date(2026, 12, 14)
wk = {mon: "1" * 44 + "0" * 4, mon + timedelta(1): "0" * 4 + "1" * 44, mon - timedelta(7): "1" * 40 + "0" * 8}
st = week_stats(wk, mon)
assert (st["count"], st["longest"], st["longest_day"], st["avg"], st["vs_prev"]) == (1, 8, mon, 44, 4)
assert week_stats({}, mon)["known"] == 0

print("ok")
