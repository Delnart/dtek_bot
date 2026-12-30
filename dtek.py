"""Графік ДТЕК: розбір даних, порівняння, розпізнавання оголошень. Без мережі й бази."""
import re
from datetime import date, datetime, timedelta
from typing import NamedTuple
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")

# Доба = рядок із 48 півгодин: "1" світло є, "0" немає, "?" можливе відключення.
HALVES = {"yes": "11", "no": "00", "first": "01", "second": "10",
          "maybe": "??", "mfirst": "?1", "msecond": "1?"}

WEEKDAYS = ["понеділок", "вівторок", "середа", "четвер", "п'ятниця", "субота", "неділя"]
WD = ["ПН", "ВТ", "СР", "ЧТ", "ПТ", "СБ", "НД"]
MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
          "серпня", "вересня", "жовтня", "листопада", "грудня"]


# Те саме для svitlo.live, за класом клітинки. on/off/f4/f5 звірено із сайтом ДТЕК на всіх 12 чергах 30.12.2026
CELLS = {"on": "11", "off": "00", "f4": "01", "f5": "10", "temp": "??", "f1": "0?", "f2": "?1", "f3": "0?"}


def stamp(text: str | None) -> datetime | None:
    """«29.12.2026 16:44» за Києвом."""
    m = re.search(r"(\d\d)\.(\d\d)\.(\d{4}) (\d\d):(\d\d)", text or "")
    return datetime(*(int(m[i]) for i in (3, 2, 1, 4, 5)), tzinfo=KYIV) if m else None


def pick(table: dict[date, dict[str, str]], queue: str, known: datetime) -> dict[date, str]:
    """{дата: 48 півгодин} однієї черги з {дата: {черга: півгодини}}. known — коли ДТЕК оновив дані.

    Уночі на сайті з'являється порожня заготовка на завтра: в усіх черг світло весь день. Справжній графік
    публікують після 20:00, тож «світло всім» зі старішою міткою означає, що графіка ще немає.
    """
    def blank(day: date) -> bool:
        return (set(table[day].values()) == {"1" * 48}
                and known < datetime(day.year, day.month, day.day, tzinfo=KYIV) - timedelta(hours=4))
    return {day: queues[queue] for day, queues in table.items() if queue in queues and not blank(day)}


def parse_days(payload: dict, queue: str) -> dict[date, str]:
    """Графік черги з JSON дзеркала. Порожній fact.data приходить від PHP як []."""
    fact = payload.get("fact") or {}
    table = {datetime.fromtimestamp(int(ts), KYIV).date():
             {q: "".join(HALVES.get(hours.get(str(h)), "??") for h in range(1, 25)) for q, hours in queues.items()}
             for ts, queues in (fact.get("data") or {}).items()}
    return pick(table, queue, stamp(fact.get("update")) or datetime(9999, 1, 1, tzinfo=KYIV))


def parse_spare(page: str) -> dict[date, dict[str, str]]:
    """Таблиці зі сторінки svitlo.live: рядок із датою і рядок «Черга 4.2» з 24 клітинок."""
    table: dict[date, dict[str, str]] = {}
    for block in re.findall(r'<table class="graph">(.*?)</table>', page, re.S):
        day = re.search(r"<td>(\d\d)\.(\d\d)\.(\d{4})</td>", block)
        row = re.search(r"<td>Черга ([\d.]+)</td>(.*?)</tr>", block, re.S)
        cells = re.findall(r'<td class="([^"]*)">', row[2]) if row else []
        if day and len(cells) == 24 and all(c in CELLS for c in cells):  # noinfo: графіка ще немає
            table.setdefault(date(*(int(day[i]) for i in (3, 2, 1))), {})[row[1]] = "".join(CELLS[c] for c in cells)
    return table


def spans(flags) -> list[tuple[int, int]]:
    """Неперервні відрізки True як [початок, кінець)."""
    out, start = [], None
    for i, f in enumerate([*flags, False]):
        if f and start is None:
            start = i
        elif not f and start is not None:
            out.append((start, i))
            start = None
    return out


def outages(slots: str) -> list[tuple[int, int]]:
    return spans(c != "1" for c in slots)


def diff(old: str, new: str) -> tuple[list, list]:
    """(де додали світло, де додали відключення)"""
    pairs = list(zip(old, new))
    return (spans(b == "1" and a != "1" for a, b in pairs),
            spans(b != "1" and a == "1" for a, b in pairs))


def clock(i: float) -> str:
    m = round(i * 30)
    return f"{m // 60:02}:{m % 60:02}"


def dur(halves: float) -> str:
    m = round(halves * 30)
    return " ".join(p for p in (f"{m // 60} год" if m >= 60 else "", f"{m % 60} хв" if m % 60 else "") if p) or "0 хв"


def ranges(sp) -> str:
    return ", ".join(f"{clock(a)}–{clock(b)}" for a, b in sp)


def human(d: date) -> str:
    return f"{WEEKDAYS[d.weekday()]}, {d.day} {MONTHS[d.month - 1]}"


def next_day(x: datetime, day: date) -> str:
    """«завтра », якщо x уже наступного дня. Північ наприкінці дня — ще «о 00:00», без «завтра»."""
    return "завтра " if x.date() > day and (x.hour, x.minute) != (0, 0) else ""


def status(days: dict[date, str], now: datetime) -> tuple[bool, datetime | None] | None:
    """(чи має бути світло зараз, коли це зміниться). Друге None, якщо далі графіка немає."""
    today = now.date()
    if today not in days:
        return None
    line = days[today] + days.get(today + timedelta(1), "")
    i = now.hour * 2 + now.minute // 30
    lit = line[i] == "1"
    for j in range(i, len(line)):
        if (line[j] == "1") != lit:
            return lit, datetime(today.year, today.month, today.day) + timedelta(minutes=30 * j)
    return lit, None


def fact_day(day: date, outs: dict, since: datetime | None, now: datetime) -> str:
    """Доба за датчиком, 1440 хвилин: "1" світло було, "0" не було, " " невідомо. outs: {початок: кінець або None}."""
    line = [" "] * 1440
    midnight = datetime(day.year, day.month, day.day)
    for a, b, c in [(since, now, "1"), *((a, b or now, "0") for a, b in outs.items())] if since else []:
        i, j = (min(1440, max(0, int((x.astimezone(KYIV).replace(tzinfo=None) - midnight).total_seconds() // 60))) for x in (a, b))
        line[i:j] = c * (j - i)
    return "".join(line)


def match(slots: str, fact: str) -> tuple[int, int]:
    """(хвилин збіглося з графіком, хвилин порівняно); «можливо» не рахуємо."""
    pairs = [(slots[m // 30], f) for m, f in enumerate(fact) if f != " " and slots[m // 30] != "?"]
    return sum(a == b for a, b in pairs), len(pairs)


# --- Оголошення з сайту («За наказом НЕК Укренерго сьогодні діють…») ---

KINDS = [  # від найсерйознішого
    ("emergency", r"екстрен", "Екстрені відключення", "🚨"),
    ("special", r"спеціальн\w* аварійн|\bсав\b", "Спеціальні аварійні відключення", "🚨"),
    ("accident", r"аварійн", "Аварійні відключення", "⚠️"),
    ("stabil", r"стабіліз|погодинн|\bгпв\b", "Стабілізаційні відключення", "🟡"),
    ("limit", r"обмежен", "Обмеження електропостачання", "🔸"),
]
# «…щоб уникнути екстрених відключень» — порада, а не оголошення
ADVICE = re.compile(r"уникн|запобіг|якщо|у разі|у випадку|можлив[іое]", re.I)
CANCEL = re.compile(r"скасов|припин|завершен|не застосов|не діють|не діє", re.I)
SCHEDULE = re.compile(r"графік|погодинн|стабіліз|\bгпв\b", re.I)
ELSEWHERE = re.compile(r"район|частин|\bм\.|\bміст|одес[аиіу]\b", re.I)


class Notice(NamedTuple):
    kind: str
    cancelled: bool
    local: bool  # False: йдеться про конкретні місця, і Подільська серед них немає
    text: str

    @property
    def title(self) -> str:
        return next(t for k, _, t, _ in KINDS if k == self.kind)

    @property
    def emoji(self) -> str:
        return "✅" if self.cancelled else next(e for k, _, _, e in KINDS if k == self.kind)

    @property
    def key(self) -> str:
        """Текст без дат і чисел, щоб «14.12 діють…» → «15.12 діють…» не було новиною."""
        return re.sub(rf"\d|{'|'.join(MONTHS)}|сьогодні|завтра|[\W_]", "", self.text.lower())


def parse_banner(text: str) -> list[Notice]:
    out = []
    for s in re.split(r"\n|(?<=\w{4}[.!])\s+(?=[А-ЯІЇЄҐ])", text or ""):
        s = s.strip(" \u200b\ufeff\xa0")
        kind = next((k for k, rx, *_ in KINDS if re.search(rx, s, re.I)), None)
        if not kind or ADVICE.search(s):
            continue
        # «графіки погодинних відключень не застосовуються» не скасовує екстрені
        cancelled = any(CANCEL.search(c) and (kind in ("stabil", "limit") or not SCHEDULE.search(c))
                        for c in re.split(r"[,;–—]", s))
        out.append(Notice(kind, cancelled, "поділь" in s.lower() or not ELSEWHERE.search(s), s))
    order = [k for k, *_ in KINDS]
    return sorted(out, key=lambda n: (n.cancelled, not n.local, order.index(n.kind)))


def banner_changes(old: str, new: str) -> tuple[list[Notice], list[Notice]]:
    """(нові оголошення, зниклі оголошення). Ремонти в інших містах сюди не потрапляють."""
    a, b = parse_banner(old), parse_banner(new)
    ak, bk = {n.key for n in a}, {n.key for n in b}
    alive = {n.kind for n in b}
    return ([n for n in b if n.key not in ak],
            [n for n in a if n.key not in bk and n.kind not in alive and not n.cancelled])
