"""Телеграм-бот графіків відключень для однієї черги в Подільську. Змінні середовища — у README."""
import asyncio
import hashlib
import hmac
import html
import json
import logging
import os
import re
from datetime import UTC, date, datetime, time, timedelta
from typing import NamedTuple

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
from dtek import (KYIV, banner_changes, clock, diff, dur, fact_day, human, match, next_day, parse_banner, parse_days,
                  parse_spare, pick, ranges, spans, stamp, status)

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
log = logging.getLogger("svitlo")

TOKEN = os.environ["BOT_TOKEN"]
QUEUE = os.environ.get("QUEUE", "").strip()
if not re.fullmatch(r"[1-6]\.[12]", QUEUE):
    raise SystemExit("Задайте QUEUE, наприклад 1.1. Чергу будинку видно на https://www.dtek-oem.com.ua/ua/shutdowns")
# asyncpg не знає channel_binding, який Neon додає в рядок підключення
DATABASE_URL = re.sub(r"channel_binding=\w+&?", "", os.environ["DATABASE_URL"]).rstrip("?&")
PUBLIC_URL = os.environ.get("RENDER_EXTERNAL_URL")  # Render задає сам; немає → локальний запуск

ADMIN_ID = os.environ.get("ADMIN_ID", "").strip()  # Telegram-id власника: /users і ручне керування світлом; порожньо → нікому

# Публічні дзеркала сайту ДТЕК (MIT): кожне читає його раз на ~5 хв. Сам сайт ботам закритий через robots.txt.
# Перше підтримує команда, друге публікує ті самі дані приблизно на хвилину раніше.
MIRRORS = ("uapowerguardkit/outage-data-ua", "osinniy/outage-data-ua-clean")
REFS = "https://github.com/%s.git/info/refs?service=git-upload-pack"
RAW = "https://raw.githubusercontent.com/%s/%s/%s"
MIRROR_LIMIT = timedelta(minutes=20)  # зазвичай дзеркало відстає до 6 хв
# Коли жодне дзеркало не бачить сайт ДТЕК, графік беремо тут: robots.txt дозволяє, сторінка важить 6 КБ.
# Серверу Render цей сайт не відповідає (30.12.2026), тож сторінку на прохання бота передає Raspberry Pi: svitlo.sh
SPARE = "https://svitlo.live/podilsk"
SPARE_EVERY = timedelta(minutes=2)
DIRECT_EVERY = timedelta(minutes=10)  # як часто пробувати самому, коли Raspberry Pi мовчить
POLL_SECONDS = 60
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
ALTER TABLE outages ADD COLUMN IF NOT EXISTS manual boolean NOT NULL DEFAULT false;
"""

bot = Bot(TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
dp = Dispatcher()
pool: asyncpg.Pool
http: aiohttp.ClientSession


class Mirror(NamedTuple):
    sha: str
    data: dict
    read: datetime  # коли дзеркало востаннє прочитало сайт ДТЕК
    update: datetime  # мітка часу самого ДТЕК


# Усе для відповідей тримаємо в пам'яті, базу чіпаємо лише при змінах: так Neon спить і не з'їдає ліміт.
days: dict[date, str] = {}
banner = ""
gone_at: datetime | None = None  # відколи на сайті немає оголошення, яке ми вважаємо чинним
mirrors: dict[str, Mirror] = {}
source = ""  # звідки й за який час графік: «ДТЕК, 29.12 16:44»
synced: datetime | None = None  # коли джерело востаннє бачило сайт ДТЕК
spare_wanted = False  # дзеркала застаріли, потрібне запасне джерело
spare_got = direct_at = datetime(2000, 1, 1, tzinfo=KYIV)  # коли отримали запасний графік і коли пробували взяти його самі
trouble = ""  # останній збій джерел: його видно на сторінці сервісу
silent = False  # чи знає власник, що джерела мовчать
started = datetime.now(KYIV)
file_ids: dict[str, str] = {}
outs: dict[datetime, datetime | None] = {}  # фактичні відключення; None — світла немає досі
power_since: datetime | None = None  # відколи знаємо, чи є світло
last_beat: datetime | None = None  # None: світло увімкнув власник, а датчик відтоді ще не озивався
by_owner = False  # нинішнє відключення вказав власник, і датчик не може назвати його хибним
power_lock = asyncio.Lock()  # стан світла міняють датчик, таймер і власник

OFF, ON = "🔴 Світло зникло", "🟢 Світло з'явилось"
ROWS = [["⚡ Світло зараз"], ["💡 Сьогодні", "🌅 Завтра"], ["🕰 Учора", "📊 Тиждень"], ["⏰ Нагадування"]]
KEYBOARD, OWNER_KEYBOARD = (
    ReplyKeyboardMarkup(resize_keyboard=True, is_persistent=True, keyboard=[[KeyboardButton(text=x) for x in row] for row in rows])
    for rows in (ROWS, [[OFF, ON], *ROWS]))


def now() -> datetime:
    return datetime.now(KYIV)


def dark_since() -> datetime | None:
    return next((a for a, b in outs.items() if b is None), None)


def keyboard(chat: int) -> ReplyKeyboardMarkup:
    return OWNER_KEYBOARD if str(chat) == ADMIN_ID else KEYBOARD


def fact(day: date) -> str:
    return fact_day(day, outs, power_since, now())


# --- Тексти й картки ---

SEVERE = ("emergency", "special", "accident")


def warning() -> str:
    n = next((n for n in parse_banner(banner) if n.local and not n.cancelled and n.kind in SEVERE), None)
    return f"Діють {n.title.lower()}: графік може не діяти" if n else ""


def stale_note() -> str:
    if synced and now() - synced > STALE:
        return f"\n\n⚠️ Дані не оновлювались з {synced.astimezone(KYIV):%d.%m %H:%M}, графік міг змінитися."
    return ""


def describe(slots: str) -> str:
    off, maybe = spans(c == "0" for c in slots), spans(c == "?" for c in slots)
    lines = [f"🌑 Без світла: {ranges(off)}" if off else "", f"❔ Можливі відключення: {ranges(maybe)}" if maybe else ""]
    return "\n".join(x for x in lines if x) + f"\n💡 Зі світлом: {dur(slots.count('1'))}" if off or maybe else "🎉 Відключень немає весь день"


def when(x: datetime, t: datetime) -> str:
    """«17:31» або «16.12 17:31», якщо це не сьогодні."""
    x = x.astimezone(KYIV)
    return f"{x:%H:%M}" if x.date() == t.date() else f"{x:%d.%m %H:%M}"


def outlook(plan: tuple, t: datetime, live: bool | None) -> str:
    """Що далі за графіком. «Увімкнуть о 17:00» не має сенсу, коли світло вже є, тож зважаємо на live."""
    planned, until = plan
    if live is None or live == planned:
        if not until:
            return ""
        left = dur((until.replace(tzinfo=KYIV) - t).total_seconds() / 1800)
        return f"{'🔌 Вимкнуть' if planned else '🔆 Увімкнуть'} {next_day(until, t.date())}о {until:%H:%M}, через {left}"
    end = f"до {until:%H:%M} {next_day(until, t.date())}".strip() if until else "до кінця доби"
    return f"📅 За графіком {'світло мало б бути' if planned else 'світла не мало б бути'} {end}"


def now_card() -> tuple[str, str]:
    t, plan, start = now(), status(days, now()), dark_since()
    on = not start if power_since else plan[0] if plan else None
    if on is None:
        return render.alert_svg("Стан невідомий", "ще немає графіка", "off", False, QUEUE), "Графіка на сьогодні ще немає." + stale_note()
    title = "Світло є" if on else "Світла немає"
    text = [f"{'🟢' if on else '🔴'} <b>{title}</b>"]
    if power_since:
        seen = [b for b in outs.values() if b]
        since = start or max(seen, default=power_since)
        hours = (t - since) // timedelta(hours=1)
        sub = f"уже {f'{hours // 24} дн {hours % 24} год' if hours >= 48 else dur((t - since).total_seconds() / 1800)}"
        text[0] += f", {sub} ({'' if start or seen else 'датчик працює '}з {when(since, t)})"
        # датчик шле сигнал щохвилини; сповіщення прийде лише після SILENCE, а тут чесно кажемо одразу
        if on and not last_beat:
            text.append("ℹ️ Так повідомив власник, датчик ще не озвався.")
        elif on and t - last_beat > timedelta(minutes=2, seconds=30):
            sub = f"датчик мовчить {dur((t - last_beat).total_seconds() / 1800)}"
            text.append(f"⚠️ {sub.capitalize()}: світло могло щойно зникнути або немає інтернету.")
    else:
        sub = "за графіком"
        text[0] += " за графіком"
    if plan and (ahead := outlook(plan, t, on)):
        text.append(f"\n{ahead}")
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
    live = not dark_since() if is_today and power_since else None
    if live is not None:
        text.append("\n🟢 Зараз світло є" if live else f"\n🔴 Зараз світла немає, з {when(dark_since(), t)}")
    if state and (ahead := outlook(state, t, live)):
        text.append(ahead if live is not None else f"\n{ahead}")
    real = fact(day) if not old else ""
    if off := spans(c == "0" for c in real):
        text.append(f"📡 Насправді не було: {ranges((a / 30, b / 30) for a, b in off)}")
    if real.strip():
        text.append("Тонка смуга під графіком показує, як було насправді.")
    if warn:
        text.append(f"\n🚨 {warn}")
    svg = render.day_svg("Новий графік" if old else name, day, days[day], QUEUE, source if day >= today else "",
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
    return render.week_svg(days, monday, today, QUEUE, source if not back else "", facts), "\n".join(text), markup if older else None


async def send(chat: int, svg: str, caption: str, markup=None) -> None:
    key = hashlib.sha1(svg.encode()).hexdigest()
    photo = file_ids.get(key) or BufferedInputFile(await asyncio.to_thread(render.png, svg), "svitlo.png")
    msg = await bot.send_photo(chat, photo, caption=caption, reply_markup=markup or keyboard(chat))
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
        text += [f"\n✅ Більше не діють: {n.title.lower()}" for n in gone]
    else:
        top, good = gone[0], True
        title = f"{top.title}: оголошення знято"
        text = [f"✅ <b>{title}</b>", "", "На сайті ДТЕК цього повідомлення більше немає."]
    svg = render.alert_svg(title, "за повідомленням ДТЕК", top.kind, good, QUEUE)
    await broadcast(lambda chat: send(chat, svg, "\n".join(text)))


async def announce_power(on: bool, start: datetime, stop: datetime | None = None) -> None:
    a, t = start.astimezone(KYIV), now()
    planned, until = status(days, t) or (None, None)
    at = f"{next_day(until, t.date())}о {until:%H:%M}" if until else ""
    if on:
        gone = dur((stop - start).total_seconds() / 1800)
        title, sub = "Світло є!", f"не було {gone}"
        text = f"🟢 <b>Світло є!</b>\nНе було {gone}: з {a:%H:%M} до {stop.astimezone(KYIV):%H:%M}."
        if until:
            text += f"\nЗа графіком {'вимкнуть' if planned else 'мали дати'} {at}."
    else:
        early = planned and until and until.replace(tzinfo=KYIV) - t < timedelta(minutes=45)
        # тиша датчика поза графіком — це або аварія, або збій інтернету, і знає це лише власник
        doubt = planned and not early and not by_owner
        title, sub = "Світло зникло", f"{'о' if by_owner else 'близько'} {a:%H:%M}"
        text = f"🔴 <b>{'Схоже, світло зникло' if doubt else title}</b> {sub}."
        if doubt:
            text += "\nЗа графіком воно мало б бути, тож це може бути й збій інтернету."
        elif planned is not None and (until or planned):
            text += f"\nЗа графіком {'мали вимкнути ' + at if early else 'воно мало б бути' if planned else 'увімкнуть ' + at}."
    svg = render.alert_svg(title, sub, "off", on, QUEUE)
    await broadcast(lambda chat: send(chat, svg, text))


# --- Стан світла: датчик, таймер тиші й власник ---

async def announce_false_alarm(start: datetime) -> None:
    reason = "Світло не зникало." if by_owner else f"З {when(start, now())} не було інтернету, а світло не зникало."
    text = f"🟢 <b>Хибна тривога.</b> {reason}"
    await broadcast(lambda chat: bot.send_message(chat, text))


async def beat(r: web.Request) -> web.Response:
    """Сигнал датчика. Аптайм відрізняє відключення (пристрій щойно завантажився) від паузи в інтернеті.
    Той самий пристрій на прохання бота («ok, schedule») надсилає сюди ж сторінку svitlo.live."""
    global power_since, last_beat
    false_alarm = False
    if not hmac.compare_digest(r.headers.get("Authorization", "").encode(), f"Bearer {POWER_KEY}".encode()):
        return web.Response(status=401, text="wrong key")
    if r.content_type == "text/html":
        if not spare_wanted:
            return web.Response(text="not needed")
        return web.Response(text="ok") if await apply_spare(await r.text()) else web.Response(status=422, text="no schedule")
    uptime = str((await r.post()).get("uptime", ""))
    if not re.fullmatch(r"[0-9]{1,9}", uptime):
        return web.Response(status=400, text="uptime?")
    t = now()
    boot = t - timedelta(seconds=int(uptime))
    async with power_lock:
        start = dark_since()
        if not power_since:
            await save("meta", "power_since", t.isoformat())
            power_since = t
        if start and boot > start:
            await pool.execute("UPDATE outages SET stop = $2 WHERE start = $1", start, boot)
            outs[start] = boot
        elif start and not by_owner:
            await pool.execute("DELETE FROM outages WHERE start = $1", start)
            del outs[start]
            false_alarm = True
        else:
            start = None  # новин немає; відключення, яке вказав власник, датчик без перезавантаження не скасовує
        if not last_beat:
            await save("meta", "muted", "")
        last_beat = t
    if false_alarm:
        await announce_false_alarm(start)
    elif start:
        await announce_power(True, start, boot)
    return web.Response(text="ok, schedule" if spare_wanted and t - spare_got >= SPARE_EVERY else "ok")


async def check_power() -> None:
    global by_owner
    async with power_lock:
        if not power_since or dark_since() or not last_beat:
            return
        back = max((b for b in outs.values() if b), default=None)
        if now() - last_beat <= (SILENCE_AFTER_RETURN if back and last_beat - back < AFTER_RETURN else SILENCE):
            return
        start = last_beat
        await pool.execute("INSERT INTO outages (start) VALUES ($1) ON CONFLICT DO NOTHING", start)
        outs[start], by_owner = None, False
    await announce_power(False, start)


async def owner_says(on: bool, at: datetime, exact: bool = True, never: bool = False) -> str:
    """Слово власника важливіше за датчик. exact=False — «щойно»; never — світло взагалі не зникало.
    Нову подію бачать усі, виправлення часу — лише власник. Повертає відповідь власнику."""
    global power_since, last_beat, by_owner
    t = now()
    async with power_lock:
        start, last = dark_since(), max(outs, default=None)
        if on and start:
            if not never and at <= start:
                return f"Не вийшло: світло зникло о {when(start, t)}, а це пізніше. Якщо воно взагалі не зникало, виберіть «Не зникало»."
            if never:
                await pool.execute("DELETE FROM outages WHERE start = $1", start)
                del outs[start]
            else:
                await pool.execute("UPDATE outages SET stop = $2 WHERE start = $1", start, at)
                outs[start] = at
            # Датчик може ще мовчати (роутер, Wi-Fi), тож до його наступного сигналу тиша нічого не означає
            await save("meta", "muted", "1")
            last_beat = None
        elif on:
            if not last:
                return "Світло є, відключень ще не було."
            if not exact:
                return f"Бот це вже знає: світло є з {when(outs[last], t)}."
            if at <= last:
                return f"Не вийшло: о {when(last, t)} світло тільки зникло."
            await pool.execute("UPDATE outages SET stop = $2 WHERE start = $1", last, at)
            outs[last] = at
            return f"Виправлено: світло є з {when(at, t)}. Нового сповіщення не було."
        else:
            before = max((b for a, b in outs.items() if b), default=None)
            if before and at < before:
                return f"Не вийшло: до {when(before, t)} світла й так не було."
            if start and not exact:
                await pool.execute("UPDATE outages SET manual = true WHERE start = $1", start)
                by_owner = True
                return f"Бот це вже знає: світла немає з {when(start, t)}."
            if start:
                await pool.execute("UPDATE outages SET start = $2, manual = true WHERE start = $1", start, at)
                del outs[start]
                outs[at], by_owner = None, True
                return f"Виправлено: світла немає з {when(at, t)}. Нового сповіщення не було."
            await pool.execute("INSERT INTO outages (start, manual) VALUES ($1, true)", at)
            outs[at], by_owner = None, True
            if not power_since:  # датчика немає: облік починається з першого слова власника
                await save("meta", "power_since", at.isoformat())
                await save("meta", "muted", "1")
                power_since, last_beat = at, None
    if never:
        await announce_false_alarm(start)
    else:
        await announce_power(on, start or at, at)
    return f"Готово, сповіщення надіслано: {'світло не зникало' if never else f'світло є з {when(at, t)}' if on else f'світла немає з {when(at, t)}'}."


async def power_loop() -> None:
    while True:
        await asyncio.sleep(30)
        try:
            await check_power()
        except Exception:
            log.exception("перевірка світла не вдалася")


# --- Дані ---

async def get_text(url: str) -> str:
    async with http.get(url, timeout=aiohttp.ClientTimeout(total=30)) as r:
        r.raise_for_status()
        return await r.text()


async def get_json(url: str):
    return json.loads(await get_text(url))


async def save(table: str, key, value: str) -> bool:
    """False, якщо таке значення вже є: під час деплою Render тримає дві копії бота, і розсилає лише одна."""
    k, v = {"days": ("day", "slots"), "meta": ("key", "value")}[table]
    return bool(await pool.fetchval(
        f"INSERT INTO {table} ({k}, {v}) VALUES ($1, $2) ON CONFLICT ({k}) DO UPDATE SET {v} = excluded.{v} "
        f"WHERE {table}.{v} <> excluded.{v} RETURNING 1", key, value))


async def read_mirror(repo: str) -> None:
    """Оновлює mirrors[repo]. Після невдачі там лишаються попередні дані, і вони самі застаріють."""
    # …/main/… GitHub кешує до 5 хв, а за номером коміту файл завжди свіжий
    sha = re.search(r"([0-9a-f]{40}) HEAD", await get_text(REFS % repo))[1]
    if repo in mirrors and mirrors[repo].sha == sha:
        return
    data = await get_json(RAW % (repo, sha, "data/odesa.json"))
    read = datetime.fromisoformat(data["lastUpdated"])
    if repo == MIRRORS[0]:  # тут lastUpdated міняється лише разом із графіком, а коли читали сайт, пише STATUS.md
        try:
            read = stamp(re.search(r"\(images/odesa/\) \| ([^|]+)\|", await get_text(RAW % (repo, sha, "STATUS.md")))[1]) or read
        except Exception as e:
            log.warning("STATUS.md: %r", e)
    mirrors[repo] = Mirror(sha, data, read, stamp(data["fact"].get("update")) or read)


async def check_banner(text: str) -> None:
    global banner, gone_at
    new, gone = banner_changes(banner, text)
    gone_severe = [n for n in gone if n.kind in SEVERE]
    if gone and not new:
        # Оголошення часто зникає на годину-другу й повертається. Кінець екстрених перечікуємо годину,
        # а зникнення звичайних не новина взагалі: відключення за графіком тривають і без нього
        gone_at = gone_at or now()
        if now() - gone_at < timedelta(hours=1 if gone_severe else 12):
            return
    gone_at = None
    if text != banner:
        fresh, banner = await save("meta", "banner", text), text
        if fresh and (new or gone_severe):
            await announce_banner(new, gone_severe)


def note(where: str, e: BaseException) -> None:
    """Збій джерела — у журнал і на сторінку сервісу. Туди лише назва помилки: сторінка публічна."""
    global trouble
    trouble = f"{now():%d.%m %H:%M} {where}: {type(e).__name__} {getattr(e, 'status', '')}".strip()
    log.warning("%s: %r", where, e)


async def apply_days(found: dict[date, str], label: str) -> None:
    global source
    source, changed, today = label, [], now().date()
    for day, slots in sorted(found.items()):
        old = days.get(day)
        if old != slots:
            first = await save("days", day, slots)
            days[day] = slots
            if first and day >= today:
                changed.append((day, old))
    for day, old in changed:
        await announce_day(day, old)


async def apply_spare(page: str) -> bool:
    """Графік зі сторінки svitlo.live. Мітки часу ДТЕК там немає, тож «завтра світло всім» приймаємо
    пізніше, після 22:00 (див. pick)."""
    global synced, spare_got, trouble
    t = now()
    found = pick(parse_spare(page), QUEUE, t - timedelta(hours=2))
    if found:
        synced, spare_got, trouble = t, t, ""
        await apply_days(found, f"svitlo.live, {t:%d.%m %H:%M}")
    return bool(found)


async def sync() -> None:
    global synced, spare_wanted, direct_at, trouble
    t = now()
    for repo, error in zip(MIRRORS, await asyncio.gather(*map(read_mirror, MIRRORS), return_exceptions=True)):
        if error:
            note(repo.split("/")[0], error)
    synced = max([m.read for m in mirrors.values()] + [synced] * bool(synced), default=None)
    fresh = [mirrors[r] for r in MIRRORS if r in mirrors and t - mirrors[r].read < MIRROR_LIMIT]
    spare_wanted = not fresh
    if fresh:
        trouble = ""
        # Оголошення завжди з одного й того самого дзеркала, щоб різниця в пробілах не здавалася новиною
        await check_banner((fresh[0].data.get("attention") or {}).get("text") or "")
        best = max(fresh, key=lambda m: (m.update, m.read))
        await apply_days(parse_days(best.data, f"GPV{QUEUE}"), f"ДТЕК, {best.update.astimezone(KYIV):%d.%m %H:%M}")
    elif t - spare_got >= 2 * SPARE_EVERY and t - direct_at >= DIRECT_EVERY:
        direct_at = t
        try:
            page = await get_text(SPARE)
        except Exception as e:
            note("svitlo.live", e)
            return
        if not await apply_spare(page):
            note("svitlo.live", ValueError("на сторінці немає графіка черги"))


async def watch_sources() -> None:
    """Без нового графіка бот просто мовчить, і це схоже на «змін немає». Тож попереджаємо власника."""
    global silent
    if now() - started < timedelta(minutes=10):
        return  # щойно запустилися: Raspberry Pi передасть графік за хвилину-дві
    stale = now() - (synced or started) > STALE
    if ADMIN_ID and stale != silent:
        silent = stale
        await bot.send_message(ADMIN_ID, "✅ Графік знову оновлюється." if not stale else
                               f"⚠️ <b>Графік не оновлюється</b>{f' з {when(synced, now())}' if synced else ''}.\n"
                               "Мовчать усі джерела: дзеркала ДТЕК і svitlo.live. Перевіряйте графік на сайті ДТЕК.")


async def backfill() -> None:
    """Дні, які бот пропустив, беремо з git-історії: «вчора» й тиждень працюють одразу."""
    repo = MIRRORS[1]  # перше дзеркало щосуботи стирає свою історію
    for i in range(1, 8):
        day = now().date() - timedelta(i)
        if day in days:
            continue
        until = datetime.combine(day, time(23, 59), KYIV).astimezone(UTC)
        commits = await get_json(f"https://api.github.com/repos/{repo}/commits?path=data/odesa.json&per_page=1&until={until:%Y-%m-%dT%H:%M:%SZ}")
        slots = parse_days(await get_json(RAW % (repo, commits[0]["sha"], "data/odesa.json")), f"GPV{QUEUE}").get(day) if commits else None
        if not slots:
            return  # глибше історії немає
        await save("days", day, slots)
        days[day] = slots
        log.info("відновлено %s", day)


async def sync_loop() -> None:
    while True:
        for step in (sync, watch_sources):
            try:
                await step()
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
    if power_since and (cur == "1") != bool(dark_since()):
        return  # світло вже дали (зазвичай раніше графіка) або його вже й так немає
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
        await m.answer(missing + stale_note(), reply_markup=keyboard(m.chat.id))


@dp.message(CommandStart())
async def start(m: Message) -> None:
    await pool.execute("INSERT INTO subscribers (chat_id) VALUES ($1) ON CONFLICT DO NOTHING", m.chat.id)
    await m.answer(
        f"Привіт! Стежу за світлом у <b>Подільську</b>, черга {QUEUE}.\n\n"
        "Напишу, щойно:\n📅 з'явиться графік на завтра\n🔄 графік зміниться\n"
        "🚨 введуть чи скасують екстрені, аварійні або стабілізаційні відключення\n\n"
        "⏰ Можу ще нагадувати за 15 хв до перемикання: /remind\n🔕 Відписатися: /stop", reply_markup=keyboard(m.chat.id))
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
    await send(m.chat.id, *week_card(0))


@dp.callback_query(F.data.regexp(r"^week:\d{1,3}$"))
async def older_week(q: CallbackQuery) -> None:
    await q.answer()
    await send(q.message.chat.id, *week_card(int(q.data[5:])))


@dp.message(Command("remind"))
@dp.message(F.text == "⏰ Нагадування")
async def toggle_remind(m: Message) -> None:
    on = await pool.fetchval("INSERT INTO subscribers (chat_id, remind) VALUES ($1, true) ON CONFLICT (chat_id) "
                             "DO UPDATE SET remind = NOT subscribers.remind RETURNING remind", m.chat.id)
    await m.answer("⏰ Нагадуватиму за 15 хв до вимкнення й увімкнення." if on else "Нагадування вимкнено.", reply_markup=keyboard(m.chat.id))


# --- Власник ---

def is_owner(e: Message | CallbackQuery) -> bool:
    return str(e.from_user.id) == ADMIN_ID


@dp.message(Command("on", "off"), F.chat.type == "private", is_owner)
@dp.message(F.text.in_({ON, OFF}), F.chat.type == "private", is_owner)
async def owner_power(m: Message) -> None:
    """Кнопка питає, коли це сталося; «/on 16:14» каже одразу."""
    t, on, start, last = now(), m.text == ON or m.text.startswith("/on"), dark_since(), max(outs, default=None)
    if hm := re.search(r"\s([01]?\d|2[0-3])[:.]([0-5]\d)\s*$", m.text):
        at = t.replace(hour=int(hm[1]), minute=int(hm[2]), second=0, microsecond=0)
        await m.answer(await owner_says(on, at - timedelta(days=at > t)), reply_markup=keyboard(m.chat.id))
        return
    side = "on" if on else "off"
    if on != bool(start):  # бот так і вважає, лишається виправити час
        if on and not last:
            await m.answer("Світло є, відключень ще не було.", reply_markup=keyboard(m.chat.id))
            return
        text = (f"Бот це вже знає: {'світло є' if on else 'світла немає'} з {when(start or outs[last], t)}.\n"
                "Якщо час інший, виберіть його, і я виправлю без нового сповіщення.")
        first = []
    else:
        text = f"<b>{m.text if m.text in (ON, OFF) else ON if on else OFF}</b>\nКоли? Щойно виберете, повідомлю всіх."
        first = [("Щойно", 0)]
    grid = [first, [(f"{n} хв тому", n) for n in (5, 10, 15)], [(f"{n} хв тому", n) for n in (20, 30, 45)],
            [("1 год тому", 60), ("1,5 год тому", 90), ("2 год тому", 120)],
            [("Не зникало", "never")] if on and start else [], [("Скасувати", "cancel")]]
    await m.answer(f"{text}\nТочний час можна написати так: <code>/{side} 16:14</code>", reply_markup=InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=x, callback_data=f"power:{side}:{n}") for x, n in row] for row in grid if row]))


@dp.callback_query(F.data.regexp(r"^power:(on|off):(\d{1,3}|never|cancel)$"), is_owner)
async def owner_power_at(q: CallbackQuery) -> None:
    await q.answer()
    _, side, n = q.data.split(":")
    if n == "cancel":
        await q.message.edit_text("Скасовано, нічого не змінено.")
        return
    await q.message.edit_reply_markup()  # щоб другий дотик не спрацював двічі
    minutes = int(n) if n.isdigit() else 0
    reply = await owner_says(side == "on", now() - timedelta(minutes=minutes), minutes > 0, n == "never")
    await q.message.edit_text(reply)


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
@dp.message(Command("users"), F.chat.type == "private", is_owner)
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

async def health(_: web.Request) -> web.Response:
    """Ззовні видно, що бот живий, звідки бере графік, яка версія коду працює і що зламалося."""
    lines = ["ok", f"графік: {source or 'ще немає'}", f"версія: {os.environ.get('RENDER_GIT_COMMIT', 'локальна')[:8]}"]
    return web.Response(text="\n".join(lines + [f"збій: {trouble}"] * bool(trouble)))


async def main() -> None:
    global pool, http, banner, power_since, last_beat, by_owner
    http = aiohttp.ClientSession(headers={"User-Agent": "svitlo-bot"})
    # min_size=0 і короткі з'єднання, щоб база могла заснути; без кешу запитів працює і через pooler
    pool = await asyncpg.create_pool(DATABASE_URL, min_size=0, max_size=4, max_inactive_connection_lifetime=30, statement_cache_size=0)
    await pool.execute(SCHEMA)
    days.update({r["day"]: r["slots"] for r in await pool.fetch("SELECT day, slots FROM days")})
    banner = await pool.fetchval("SELECT value FROM meta WHERE key = 'banner'") or ""
    rows = await pool.fetch("SELECT start, stop, manual FROM outages ORDER BY start")
    outs.update({r["start"]: r["stop"] for r in rows})
    by_owner = any(r["manual"] and not r["stop"] for r in rows)
    since = await pool.fetchval("SELECT value FROM meta WHERE key = 'power_since'")
    power_since = datetime.fromisoformat(since) if since else None
    # ponytail: після перезапуску бота попередній сигнал невідомий, тож відключення, що почалося тоді, рахуємо від старту.
    # Писати кожен сигнал у базу не можна: Neon ніколи не засне й вичерпає безкоштовний ліміт.
    muted = await pool.fetchval("SELECT value FROM meta WHERE key = 'muted'")
    last_beat = None if muted else now()
    try:
        await backfill()
    except Exception as e:
        log.warning("історію не відновлено: %r", e)

    app = web.Application()
    app.router.add_get("/", health)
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
