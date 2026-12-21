"""Телеграм-бот графіків відключень для однієї черги в Подільську. Змінні середовища — у README."""
import asyncio
import hashlib
import hmac
import html
import logging
import os
import re
from datetime import UTC, date, datetime, time, timedelta

import aiohttp
import asyncpg
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (BotCommand, BufferedInputFile, CallbackQuery, InlineKeyboardButton,
                           InlineKeyboardMarkup, KeyboardButton, Message, ReplyKeyboardMarkup)
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web

import render
from dtek import (KYIV, banner_changes, clock, diff, dur, fact_day, human, match, parse_banner, parse_days,
                  ranges, spans, status)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("svitlo")

TOKEN = os.environ["BOT_TOKEN"]
QUEUE = os.environ.get("QUEUE", "").strip()
if not re.fullmatch(r"[1-6]\.[12]", QUEUE):
    raise SystemExit("Задайте QUEUE, наприклад 1.1. Чергу будинку видно на https://www.dtek-oem.com.ua/ua/shutdowns")
# asyncpg не знає channel_binding, який Neon додає в рядок підключення
DATABASE_URL = re.sub(r"channel_binding=\w+&?", "", os.environ["DATABASE_URL"]).rstrip("?&")
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL")  # Render задає сам; немає → локальний запуск

ADMIN_ID = os.environ.get("ADMIN_ID", "").strip()  # Telegram-id того, кому доступна /users; порожньо → нікому

# Публічне дзеркало сайту ДТЕК (MIT), оновлюється кожні ~5 хв. Сам сайт ботам закритий через robots.txt.
REPO = "Baskerville42/outage-data-ua"
RAW = f"https://raw.githubusercontent.com/{REPO}/%s/data/odesa.json"
POLL_SECONDS = 120
STALE = timedelta(hours=2)
LEAD = timedelta(minutes=15)  # за скільки нагадувати; межі графіка кратні 30 хв

# Датчик світла: пристрій, увімкнений лише в розетку, щохвилини шле сюди свій аптайм (див. README)
POWER_KEY = os.environ.get("POWER_KEY", "")
SILENCE = timedelta(minutes=5)  # довше за перезавантаження роутера
# Щойно світло дали, роутер перемикають із павербанка на розетку, і Wi-Fi може зникнути надовго
SILENCE_AFTER_RETURN, AFTER_RETURN = timedelta(minutes=15), timedelta(hours=1)

SCHEMA = """
CREATE TABLE IF NOT EXISTS subscribers (chat_id bigint PRIMARY KEY, remind boolean NOT NULL DEFAULT false);
CREATE TABLE IF NOT EXISTS days (day date PRIMARY KEY, slots text NOT NULL);
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value text NOT NULL);
CREATE TABLE IF NOT EXISTS outages (start timestamptz PRIMARY KEY, stop timestamptz);
"""

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
pool: asyncpg.Pool
http: aiohttp.ClientSession

# Усе для відповідей тримаємо в пам'яті, базу чіпаємо лише при змінах: так Neon спить і не з'їдає ліміт.
days: dict[date, str] = {}
banner = ""
banner_gone = False
updated = ""
synced: datetime | None = None
file_ids: dict[str, str] = {}
outs: dict[datetime, datetime | None] = {}  # фактичні відключення; None — світла немає досі
power_since: datetime | None = None  # відколи працює датчик
last_beat: datetime

KEYBOARD = ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True, keyboard=[
    [KeyboardButton(text="⚡ Світло зараз")],
    [KeyboardButton(text="💡 Сьогодні"), KeyboardButton(text="🌅 Завтра")],
    [KeyboardButton(text="🕰 Учора"), KeyboardButton(text="📊 Тиждень")],
    [KeyboardButton(text="⏰ Нагадування")],
])


def now() -> datetime:
    return datetime.now(KYIV)


def dark_since() -> datetime | None:
    return next((a for a, b in outs.items() if b is None), None)


def fact(day: date) -> str:
    return fact_day(day, outs, power_since, now())


# --- Тексти й картки ---

def warning() -> str:
    n = next((n for n in parse_banner(banner)
              if n.local and not n.cancelled and n.kind in ("emergency", "special", "accident")), None)
    return f"Діють {n.title.lower()}: графік може не діяти" if n else ""


def stale_note() -> str:
    if synced and now() - synced > STALE:
        return f"\n\n⚠️ Дані не оновлювались з {synced.astimezone(KYIV):%d.%m %H:%M}, графік міг змінитися."
    return ""


def describe(slots: str) -> str:
    off, maybe = spans(c == "0" for c in slots), spans(c == "?" for c in slots)
    lines = [f"🌑 Без світла: {ranges(off)}" if off else "", f"❔ Можливі відключення: {ranges(maybe)}" if maybe else ""]
    return "\n".join(x for x in lines if x) + f"\n💡 Зі світлом: {dur(slots.count('1'))}" if off or maybe else "🎉 Відключень немає весь день"


def next_switch(state: tuple, t: datetime) -> str:
    """«вимкнуть о 20:30, через 2 год» за результатом status(), коли state[1] відоме."""
    when = "" if state[1].date() == t.date() else "завтра "
    left = dur((state[1].replace(tzinfo=KYIV) - t).total_seconds() / 1800)
    return f"{'вимкнуть' if state[0] else 'увімкнуть'} {when}о {state[1]:%H:%M}, через {left}"


def now_card() -> tuple[str, str]:
    t, plan, start = now(), status(days, now()), dark_since()
    on = not start if power_since else plan[0] if plan else None
    if on is None:
        return render.alert_svg("Стан невідомий", "ще немає графіка", "off", False, QUEUE), "Графіка на сьогодні ще немає." + stale_note()
    title = "Світло є" if on else "Світла немає"
    text = [f"{'🟢' if on else '🔴'} <b>{title}</b>"]
    if power_since:
        seen = [b for b in outs.values() if b]
        since = (start or max(seen, default=power_since)).astimezone(KYIV)
        sub = f"уже {dur((t - since).total_seconds() / 1800)}"
        at = f"{since:%H:%M}" if since.date() == t.date() else f"{since:%d.%m %H:%M}"
        text[0] += f", {sub}" + (f" (з {at})" if start or seen else f" (датчик працює з {at})")
        # датчик шле сигнал щохвилини; сповіщення прийде лише після SILENCE, а тут чесно кажемо одразу
        if on and t - last_beat > timedelta(minutes=2, seconds=30):
            sub = f"датчик мовчить {dur((t - last_beat).total_seconds() / 1800)}"
            text.append(f"⚠️ {sub.capitalize()}: світло могло щойно зникнути або немає інтернету.")
    else:
        sub = "за графіком"
        text[0] += " за графіком"
    if plan:
        if plan[0] != on:
            text.append(f"За графіком {'світло мало б бути' if plan[0] else 'світла не мало б бути'}.")
        if plan[1]:
            text.append(f"\n📅 Далі за графіком: {next_switch(plan, t)}")
    if warn := warning():
        text.append(f"\n🚨 {warn}")
    return render.alert_svg(title, sub, "off", on, QUEUE), "\n".join(text) + stale_note()


def day_card(day: date, head: str = "", old: str | None = None) -> tuple[str, str]:
    t, today = now(), now().date()
    name = {0: "Сьогодні", 1: "Завтра", -1: "Учора"}.get((day - today).days, "Графік")
    is_today = day == today
    state = status(days, t) if is_today else None
    warn = warning() if is_today else ""
    text = [f"<b>{head or name}</b>, {human(day)}"]
    if old:
        plus, minus = diff(old, days[day])
        text += [f"➕ Світло додали: {ranges(plus)}"] if plus else []
        text += [f"➖ Світло забрали: {ranges(minus)}"] if minus else []
        text += ["Уточнили можливі відключення"] if not plus and not minus else []
        text.append("")
    text.append(describe(days[day]))
    if state and state[1]:
        text.append(f"\n{'🔌' if state[0] else '🔆'} {next_switch(state, t).capitalize()}")
    live = not dark_since() if is_today and power_since else None
    if live is not None:
        text.append("\n🟢 Зараз світло є" if live else f"\n🔴 Зараз світла немає, з {dark_since().astimezone(KYIV):%H:%M}")
    real = fact(day) if not old else ""
    if off := spans(c == "0" for c in real):
        text.append(f"📡 Насправді не було: {ranges((a / 30, b / 30) for a, b in off)}")
    if real.strip():
        text.append("Тонка смуга під графіком показує, як було насправді.")
    if warn:
        text.append(f"\n🚨 {warn}")
    svg = render.day_svg("Новий графік" if old else name, day, days[day], QUEUE, updated[:5] + updated[10:] if day >= today else "",
                         old, t if is_today else None, state, warn, real, live)
    return svg, "\n".join(text) + stale_note()


def week_card(back: int) -> tuple[str, str, InlineKeyboardMarkup | None]:
    today = now().date()
    monday = today - timedelta(today.weekday() + 7 * back)
    st = render.week_stats(days, monday)
    facts = {d: fact(d) for d in (monday + timedelta(i) for i in range(7))}
    text = [f"<b>{'Цей тиждень' if not back else 'Минулий тиждень' if back == 1 else 'Тиждень'}</b>"]
    if st["known"]:
        text.append(f"💡 У середньому зі світлом {dur(round(st['avg']))} на добу")
        if st["vs_prev"]:
            text.append(f"{'📈' if st['vs_prev'] > 0 else '📉'} На {dur(abs(st['vs_prev']))} {'більше' if st['vs_prev'] > 0 else 'менше'} "
                        "світла, ніж за ті самі дні тижнем раніше")
        pairs = [match(days[d], f) for d, f in facts.items() if d in days]
        if total := sum(n for _, n in pairs):
            text.append(f"📡 Насправді без світла: {dur(sum(f.count('0') for f in facts.values()) / 30)}")
            text.append(f"🎯 Збіг із графіком: {sum(m for m, _ in pairs) * 100 // total}%")
        else:
            text.append("\nЦе за графіком ДТЕК, а не за фактичними відключеннями.")
    else:
        text.append("Даних за цей тиждень немає.")
    older = any(monday - timedelta(i) in days for i in range(1, 8))
    markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="◀️ Тиждень раніше", callback_data=f"week:{back + 1}")]])
    return render.week_svg(days, monday, today, QUEUE, updated[:5] + updated[10:] if not back else "", facts), "\n".join(text), markup if older else None


async def send(chat: int, svg: str, caption: str, markup=KEYBOARD) -> None:
    key = hashlib.sha1(svg.encode()).hexdigest()
    photo = file_ids.get(key) or BufferedInputFile(await asyncio.to_thread(render.png, svg), "svitlo.png")
    msg = await bot.send_photo(chat, photo, caption=caption, reply_markup=markup)
    if len(file_ids) > 500:
        file_ids.clear()
    file_ids[key] = msg.photo[-1].file_id  # решті підписників картинку не завантажуємо вдруге


# --- Розсилка ---

async def broadcast(deliver, only_remind: bool = False) -> None:
    """deliver(chat_id) для кожного підписника.
    ponytail: послідовно, ~20 повідомлень/с; черга в базі, якщо підписників стануть тисячі."""
    rows = await pool.fetch("SELECT chat_id FROM subscribers" + (" WHERE remind" if only_remind else ""))
    log.info("розсилка: %d", len(rows))
    for (chat,) in rows:
        for _ in range(3):
            try:
                await deliver(chat)
            except TelegramRetryAfter as e:
                await asyncio.sleep(e.retry_after + 1)
                continue
            except TelegramForbiddenError:  # бота заблокували
                await pool.execute("DELETE FROM subscribers WHERE chat_id = $1", chat)
            except Exception:
                log.exception("не доставлено %s", chat)
            break
        await asyncio.sleep(.05)


async def announce_day(day: date, old: str | None) -> None:
    when = "сьогодні" if day == now().date() else "завтра"
    svg, caption = day_card(day, f"🔄 Графік на {when} змінився" if old else f"📅 З'явився графік на {when}", old)
    await broadcast(lambda chat: send(chat, svg, caption))


async def announce_banner(new: list, gone: list) -> None:
    if new:
        top = new[0]
        title = top.title + (" скасовано" if top.cancelled else "" if top.local else " в частині області")
        text = [f"{top.emoji} <b>{title}</b>", "", *(html.escape(n.text[:600]) for n in new[:3])]
        if not top.local:
            text.append("\nПодільськ у повідомленні не згадано.")
        good = top.cancelled
        # повернення від екстрених до звичайних графіків — головна новина такого повідомлення
        text += [f"\n✅ Більше не діють: {n.title.lower()}" for n in gone if n.kind in ("emergency", "special", "accident")]
    else:
        top, good = gone[0], True
        title = f"{top.title}: оголошення знято"
        text = [f"✅ <b>{title}</b>", "", "На сайті ДТЕК цього повідомлення більше немає."]
    svg = render.alert_svg(title, "за повідомленням ДТЕК", top.kind, good, QUEUE)
    await broadcast(lambda chat: send(chat, svg, "\n".join(text)))


async def announce_power(on: bool, start: datetime, stop: datetime | None = None) -> None:
    a = start.astimezone(KYIV)
    plan = status(days, now())
    if on:
        gone = dur((stop - start).total_seconds() / 1800)
        title, sub = "Світло є!", f"не було {gone}"
        text = f"🟢 <b>Світло є!</b>\nНе було {gone}: з {a:%H:%M} до {stop.astimezone(KYIV):%H:%M}."
        if plan and plan[0] and plan[1]:
            text += f"\nЗа графіком вимкнуть о {plan[1]:%H:%M}."
    else:
        title, sub = "Світло зникло", f"близько {a:%H:%M}"
        text = f"🔴 <b>Світло зникло</b> близько {a:%H:%M}."
        if plan and plan[0]:
            text += "\nЗа графіком воно мало б бути."
        elif plan and plan[1]:
            text += f"\nЗа графіком увімкнуть о {plan[1]:%H:%M}."
    svg = render.alert_svg(title, sub, "off", on, QUEUE)
    await broadcast(lambda chat: send(chat, svg, text))


# --- Датчик світла ---

async def beat(r: web.Request) -> web.Response:
    """Сигнал датчика. Аптайм відрізняє відключення (пристрій щойно завантажився) від паузи в інтернеті."""
    global power_since, last_beat
    if not hmac.compare_digest(r.headers.get("Authorization", "").encode(), f"Bearer {POWER_KEY}".encode()):
        return web.Response(status=401, text="wrong key")
    uptime = str((await r.post()).get("uptime", ""))
    if not re.fullmatch(r"[0-9]{1,9}", uptime):
        return web.Response(status=400, text="uptime?")
    t = now()
    boot, start = t - timedelta(seconds=int(uptime)), dark_since()
    if not power_since:
        await save("meta", "power_since", t.isoformat())
        power_since = t
    if start and boot > start:
        await pool.execute("UPDATE outages SET stop = $2 WHERE start = $1", start, boot)
        outs[start] = boot
    elif start:
        await pool.execute("DELETE FROM outages WHERE start = $1", start)
        del outs[start]
    last_beat = t
    if start and boot > start:
        await announce_power(True, start, boot)
    elif start:
        await broadcast(lambda chat: bot.send_message(
            chat, f"🟢 <b>Хибна тривога.</b> З {start.astimezone(KYIV):%H:%M} не було інтернету, а світло не зникало."))
    return web.Response(text="ok")


async def check_power() -> None:
    if not power_since or dark_since():
        return
    back = max((b for b in outs.values() if b), default=None)
    limit = SILENCE_AFTER_RETURN if back and last_beat - back < AFTER_RETURN else SILENCE
    if now() - last_beat > limit:
        start = last_beat
        await pool.execute("INSERT INTO outages (start) VALUES ($1) ON CONFLICT DO NOTHING", start)
        outs[start] = None
        await announce_power(False, start)


async def power_loop() -> None:
    while True:
        await asyncio.sleep(30)
        try:
            await check_power()
        except Exception:
            log.exception("перевірка світла не вдалася")


# --- Дані ---

async def get_json(url: str):
    async with http.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
        r.raise_for_status()
        return await r.json(content_type=None)


async def save(table: str, key, value: str) -> bool:
    """False, якщо таке значення вже є: під час деплою Render тримає дві копії бота, і розсилає лише одна."""
    k, v = {"days": ("day", "slots"), "meta": ("key", "value")}[table]
    return bool(await pool.fetchval(
        f"INSERT INTO {table} ({k}, {v}) VALUES ($1, $2) ON CONFLICT ({k}) DO UPDATE SET {v} = excluded.{v} "
        f"WHERE {table}.{v} <> excluded.{v} RETURNING 1", key, value))


async def sync() -> None:
    global updated, synced, banner, banner_gone
    data = await get_json(RAW % "main")
    updated, synced = data["fact"].get("update") or "", datetime.fromisoformat(data["lastUpdated"])
    changed = []
    for day, slots in sorted(parse_days(data, f"GPV{QUEUE}").items()):
        old = days.get(day)
        if old != slots:
            fresh = await save("days", day, slots)
            days[day] = slots
            if fresh and day >= now().date():
                changed.append((day, old))

    # Спершу тип відключень: екстрені важливіші за новий графік
    text = (data.get("attention") or {}).get("text") or ""
    if text != banner:
        if not text and not banner_gone:
            banner_gone = True  # зникнення підтверджуємо наступним опитуванням
        else:
            fresh, old_text = await save("meta", "banner", text), banner
            banner, banner_gone = text, False
            new, gone = banner_changes(old_text, text)
            if fresh and (new or gone):
                await announce_banner(new, gone)
    for day, old in changed:
        await announce_day(day, old)


async def backfill() -> None:
    """Дні, які бот пропустив, беремо з git-історії дзеркала: «вчора» й тиждень працюють одразу."""
    for i in range(1, 8):
        day = now().date() - timedelta(i)
        if day in days:
            continue
        until = datetime.combine(day, time(23, 59), KYIV).astimezone(UTC)
        commits = await get_json(f"https://api.github.com/repos/{REPO}/commits?path=data/odesa.json&per_page=1&until={until:%Y-%m-%dT%H:%M:%SZ}")
        slots = parse_days(await get_json(RAW % commits[0]["sha"]), f"GPV{QUEUE}").get(day) if commits else None
        if not slots:
            return  # глибше історії немає
        await save("days", day, slots)
        days[day] = slots
        log.info("відновлено %s", day)


async def sync_loop() -> None:
    while True:
        try:
            await sync()
        except Exception:
            log.exception("оновлення не вдалося")
        if PUBLIC_URL:  # Render Free засинає після 15 хв без вхідних запитів
            try:
                async with http.get(PUBLIC_URL, timeout=aiohttp.ClientTimeout(total=30)):
                    pass
            except Exception as e:
                log.warning("самопінг: %r", e)
        await asyncio.sleep(POLL_SECONDS)


async def remind(t: datetime) -> None:
    """t — момент через LEAD від зараз. Пише, якщо на ньому графік перемикається."""
    i, before = t.hour * 2 + t.minute // 30, t - timedelta(minutes=30)
    cur, prev = days.get(t.date(), "")[i:i + 1], days.get(before.date(), "")[before.hour * 2 + before.minute // 30:][:1]
    if not cur or not prev or (cur == "1") == (prev == "1"):
        return
    _, until = status(days, t)
    what = "увімкнуть світло" if cur == "1" else "можуть вимкнути світло" if cur == "?" else "вимкнуть світло"
    text = f"{'🔆' if cur == '1' else '🔌'} <b>О {clock(i)} {what}</b>"
    if until:
        text += f" до {until:%H:%M}"
    text += "\nЗа графіком ДТЕК, через 15 хв."
    if warn := warning():
        text += f"\n\n🚨 {warn}"
    await broadcast(lambda chat: bot.send_message(chat, text), only_remind=True)


async def remind_loop() -> None:
    while True:
        t = now()
        wait = (15 - t.minute % 30) * 60 - t.second
        await asyncio.sleep((wait if wait > 0 else wait + 1800) + 1)  # о :15 та :45
        try:
            await remind(now() + LEAD)
        except Exception:
            log.exception("нагадування не вдалося")


# --- Команди ---

async def reply_day(m: Message, shift: int, missing: str) -> None:
    day = now().date() + timedelta(shift)
    if day in days:
        await send(m.chat.id, *day_card(day))
    else:
        await m.answer(missing + stale_note(), reply_markup=KEYBOARD)


@dp.message(CommandStart())
async def start(m: Message) -> None:
    await pool.execute("INSERT INTO subscribers (chat_id) VALUES ($1) ON CONFLICT DO NOTHING", m.chat.id)
    await m.answer(
        f"Привіт! Стежу за світлом у <b>Подільську</b>, черга {QUEUE}.\n\n"
        "Напишу, щойно:\n📅 з'явиться графік на завтра\n🔄 графік зміниться\n"
        "🚨 введуть чи скасують екстрені, аварійні або стабілізаційні відключення\n\n"
        "⏰ Можу ще нагадувати за 15 хв до перемикання: /remind\n🔕 Відписатися: /stop", reply_markup=KEYBOARD)
    await today(m)


@dp.message(Command("stop"))
async def stop(m: Message) -> None:
    await pool.execute("DELETE FROM subscribers WHERE chat_id = $1", m.chat.id)
    await m.answer("🔕 Більше не турбуватиму. Команди працюють і далі, а повернути сповіщення можна через /start.")


@dp.message(Command("now"))
@dp.message(F.text == "⚡ Світло зараз")
async def light_now(m: Message) -> None:
    await send(m.chat.id, *now_card())


@dp.message(Command("today"))
@dp.message(F.text == "💡 Сьогодні")
async def today(m: Message) -> None:
    await reply_day(m, 0, "Графіка на сьогодні ще немає. Надішлю, щойно ДТЕК його опублікує.")


@dp.message(Command("tomorrow"))
@dp.message(F.text == "🌅 Завтра")
async def tomorrow(m: Message) -> None:
    await reply_day(m, 1, "Графіка на завтра ще немає. Зазвичай він з'являється ввечері, тоді одразу надішлю.")


@dp.message(Command("yesterday"))
@dp.message(F.text == "🕰 Учора")
async def yesterday(m: Message) -> None:
    await reply_day(m, -1, "За вчора даних немає.")


@dp.message(Command("week"))
@dp.message(F.text == "📊 Тиждень")
async def week(m: Message) -> None:
    svg, caption, markup = week_card(0)
    await send(m.chat.id, svg, caption, markup or KEYBOARD)


@dp.callback_query(F.data.regexp(r"^week:\d{1,3}$"))
async def older_week(q: CallbackQuery) -> None:
    await q.answer()
    svg, caption, markup = week_card(int(q.data[5:]))
    await send(q.message.chat.id, svg, caption, markup or KEYBOARD)


@dp.message(Command("remind"))
@dp.message(F.text == "⏰ Нагадування")
async def toggle_remind(m: Message) -> None:
    on = await pool.fetchval("INSERT INTO subscribers (chat_id, remind) VALUES ($1, true) ON CONFLICT (chat_id) "
                             "DO UPDATE SET remind = NOT subscribers.remind RETURNING remind", m.chat.id)
    await m.answer("⏰ Нагадуватиму за 15 хв до вимкнення й увімкнення." if on else "Нагадування вимкнено.", reply_markup=KEYBOARD)


async def who(chat: int) -> str:
    """Тег та ім'я беремо в Telegram на льоту: у базі їх не зберігаємо, і вони не застарівають."""
    try:
        c = await bot.get_chat(chat)
    except TelegramRetryAfter as e:
        await asyncio.sleep(e.retry_after + 1)
        return await who(chat)
    except Exception:
        return f"<code>{chat}</code> (недоступний)"
    name = html.escape(c.full_name or str(chat))
    if c.username:
        return f"@{c.username} – {name}"
    return f'<a href="tg://user?id={chat}">{name}</a> (без тега)' if c.type == "private" else f"{name} (група)"


# лише в особистому чаті, щоб список не потрапив у групу; для решти команди ніби немає
@dp.message(Command("users"), F.chat.type == "private", lambda m: str(m.from_user.id) == ADMIN_ID)
async def users(m: Message) -> None:
    rows = await pool.fetch("SELECT chat_id, remind FROM subscribers ORDER BY chat_id")
    parts = [f"👥 <b>Підписників: {len(rows)}</b>, з нагадуваннями ⏰: {sum(r['remind'] for r in rows)}\n"]
    for n, r in enumerate(rows, 1):
        line = f"\n{n}. {await who(r['chat_id'])}{' ⏰' if r['remind'] else ''}"
        if len(parts[-1]) + len(line) > 4000:  # межа повідомлення Telegram — 4096
            parts.append("")
        parts[-1] += line
    for p in parts:
        await m.answer(p)


# --- Запуск ---

async def main() -> None:
    global pool, http, banner, power_since, last_beat
    http = aiohttp.ClientSession(headers={"User-Agent": "svitlo-bot"})
    # min_size=0 і короткі з'єднання, щоб база могла заснути; без кешу запитів працює і через pooler
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=0, max_size=4, max_inactive_connection_lifetime=30, statement_cache_size=0)
    await pool.execute(SCHEMA)
    days.update({r["day"]: r["slots"] for r in await pool.fetch("SELECT day, slots FROM days")})
    banner = await pool.fetchval("SELECT value FROM meta WHERE key = 'banner'") or ""
    outs.update({r["start"]: r["stop"] for r in await pool.fetch("SELECT start, stop FROM outages ORDER BY start")})
    since = await pool.fetchval("SELECT value FROM meta WHERE key = 'power_since'")
    power_since = datetime.fromisoformat(since) if since else None
    # ponytail: після перезапуску бота попередній сигнал невідомий, тож відключення, що почалося тоді, рахуємо від старту.
    # Писати кожен сигнал у базу не можна: Neon ніколи не засне й вичерпає безкоштовний ліміт.
    last_beat = now()
    try:
        await backfill()
    except Exception as e:
        log.warning("історію не відновлено: %r", e)

    app = web.Application()
    app.router.add_get("/", lambda _: web.Response(text="ok"))
    if POWER_KEY:
        app.router.add_post("/power", beat)
    secret = hashlib.sha256(TOKEN.encode()).hexdigest()
    SimpleRequestHandler(dp, bot, secret_token=secret).register(app, "/webhook")
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.environ.get("PORT", 10000))).start()

    await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in (
        ("now", "Чи є світло зараз"), ("today", "Графік на сьогодні"), ("tomorrow", "Графік на завтра"), ("yesterday", "Графік за вчора"),
        ("week", "Тиждень на одній картинці"), ("remind", "Нагадування за 15 хв"), ("stop", "Вимкнути сповіщення"))])
    loops = asyncio.gather(sync_loop(), remind_loop(), power_loop())
    if PUBLIC_URL:
        await bot.set_webhook(f"{PUBLIC_URL}/webhook", secret_token=secret, allowed_updates=dp.resolve_used_update_types())
        await loops
    else:
        await bot.delete_webhook()
        await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
