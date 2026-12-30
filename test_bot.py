"""python test_bot.py — стан світла, нагадування, оголошення й вибір джерела, без мережі та бази."""
import asyncio
import os
from datetime import date, datetime, timedelta

os.environ.update(BOT_TOKEN="1:test", QUEUE="4.2", DATABASE_URL="x", ADMIN_ID="100", POWER_KEY="key")
import bot as B
from dtek import KYIV

T = lambda h, m=0, s=0, d=28: datetime(2026, 12, d, h, m, s, tzinfo=KYIV)
D = date(2026, 12, 28)
sent: list[str] = []


class Pool:  # база лише зберігає; рішення бот приймає за пам'яттю
    async def execute(self, *a): ...
    async def fetchval(self, *a): return 1


async def broadcast(deliver, only_remind=False):
    await deliver(1)


async def send(chat, svg, caption, markup=None):
    sent.append(caption)


class Request:
    def __init__(self, uptime=0, page=None, key="key"):
        self.headers, self.uptime, self.page = {"Authorization": f"Bearer {key}"}, uptime, page
        self.content_type = "text/html" if page is not None else "application/x-www-form-urlencoded"
    async def post(self): return {"uptime": str(self.uptime)}
    async def text(self): return self.page


def spare_page(day, *cells):
    row = "".join(f'<td class="{c}">x</td>' for c in cells)
    return f'<table class="graph"><tr><td>{day}</td></tr><tr><td>Черга 4.2</td>{row}</tr></table>'


TODAY = spare_page("30.12.2026", *["on"] * 17, "f5", *["off"] * 3, *["on"] * 3)  # 17:30–21:00


async def message(chat, text, **kw):
    sent.append(text)

B.pool, B.broadcast, B.send = Pool(), broadcast, send
B.Bot.send_message = lambda self, chat, text, **kw: message(chat, text)


def at(t):
    B.now = lambda: t


def news():
    out = sent[:]
    sent.clear()
    return out


def reset(outs=None, last_beat=None, muted=False):
    B.outs.clear()
    B.outs.update(outs or {})
    B.power_since, B.by_owner, B.last_beat = T(0, d=20), False, None if muted else last_beat
    B.days.clear()
    B.days[D] = "1" * 26 + "0" * 8 + "1" * 14  # 13:00–17:00
    B.mirrors.clear()
    B.spare_wanted, B.spare_got, B.started, B.silent = False, T(0, d=1), T(0, d=1), False
    sent.clear()


async def beat(t, boot):
    at(t)
    return (await B.beat(Request(int((t - boot).total_seconds())))).text


async def reminders():
    # 28.12: світло дали о 16:34, а о 16:45 бот писав «О 17:00 увімкнуть»
    reset({T(13, 4): T(16, 34)})
    await B.remind(T(17, 0, 1))
    assert news() == []
    reset({T(13, 4): None})
    await B.remind(T(17, 0, 1))
    assert "О 17:00 увімкнуть світло" in news()[0]
    await B.remind(T(13, 0, 1))  # світла вже немає, «вимкнуть» зайве
    assert news() == []
    reset()
    await B.remind(T(13, 0, 1))
    assert "О 13:00 вимкнуть світло</b> до 17:00" in news()[0]


async def owner():
    # Зникло: слово власника, і живий датчик його не скасовує
    reset(last_beat=T(10))
    at(T(10, 0, 30))
    assert "світла немає з 10:00" in await B.owner_says(False, T(10, 0, 30), exact=False)
    assert "Світло зникло</b> о 10:00" in news()[0] and B.by_owner
    await beat(T(10, 1), boot=T(3))
    assert news() == [] and B.dark_since()
    assert "вже знає" in await B.owner_says(False, T(10, 1), exact=False) and news() == []
    assert "Виправлено" in await B.owner_says(False, T(9, 50)) and list(B.outs) == [T(9, 50)] and news() == []
    # …а перезавантаження датчика означає, що світло справді дали
    await beat(T(11, 1), boot=T(11))
    assert "Не було 1 год 10 хв: з 09:50 до 11:00" in news()[0]

    # З'явилось 20 хв тому, а датчик мовчить: таймер не має знову оголосити відключення
    reset({T(13, 4): None}, last_beat=T(13, 4))
    at(T(16, 54))
    assert "світло є з 16:34" in await B.owner_says(True, T(16, 34))
    assert "з 13:04 до 16:34" in news()[0] and "мали дати о 17:00" not in sent
    at(T(18))
    await B.check_power()
    assert news() == [] and "датчик ще не озвався" in B.now_card()[1]
    await beat(T(18, 1), boot=T(16, 36))
    at(T(18, 7))
    await B.check_power()  # датчик озвався й замовк: автоматика знову працює
    assert len(news()) == 1 and B.dark_since() == T(18, 1) and not B.by_owner

    # Автоматика запізнилася: виправити час уже закритого відключення, без сповіщень
    reset({T(13, 4): T(16, 34)}, last_beat=T(16, 50))
    at(T(16, 50))
    assert "Виправлено" in await B.owner_says(True, T(16, 14)) and B.outs == {T(13, 4): T(16, 14)}
    assert "Не вийшло" in await B.owner_says(True, T(13)) and "Не вийшло" in await B.owner_says(False, T(16))
    assert news() == []

    # Збій інтернету, як 20.12 о 01:23
    reset({T(1, 23): None}, last_beat=T(1, 23))
    at(T(1, 40))
    assert "не зникало" in await B.owner_says(True, T(1, 40), exact=False, never=True)
    assert "Хибна тривога" in news()[0] and not B.outs
    await B.check_power()
    assert news() == []


async def sensor():
    reset(last_beat=T(10))
    at(T(10, 6))
    await B.check_power()
    assert "Схоже, світло зникло" in news()[0]  # поза графіком: може бути й інтернет
    await beat(T(10, 9), boot=T(3))
    assert "Хибна тривога" in news()[0] and not B.outs
    reset(last_beat=T(13, 2))
    at(T(13, 8))
    await B.check_power()
    assert "<b>Світло зникло</b> близько 13:02.\nЗа графіком увімкнуть о 17:00" in news()[0]
    await beat(T(16, 35), boot=T(16, 34))
    assert "мали дати о 17:00" in news()[0]


async def banners():
    # Ніч 16–17.12: оголошення двічі зникало на 34 і 104 хв, а бот щоразу писав «знято» і «діють»
    stab = "За наказом НЕК Укренерго сьогодні діють стабілізаційні відключення електроенергії."
    reset()
    B.banner = stab
    for t, text in ((T(22, 24), ""), (T(22, 58), stab), (T(23, 50), ""), (T(1, 34, d=29), stab)):
        at(t)
        await B.check_banner(text)
    assert news() == [] and B.banner == stab
    await B.check_banner("Застосовано екстрені відключення.")
    assert "Екстрені відключення" in news()[0]
    for m in (0, 30, 59):
        at(T(3, m, d=29))
        await B.check_banner("Ми проводимо технічні роботи.")
    assert news() == [] and B.warning()
    at(T(4, 1, d=29))
    await B.check_banner("Ми проводимо технічні роботи.")
    assert "оголошення знято" in news()[0] and not B.warning()


async def sources():
    team, copy = B.MIRRORS
    page, repos, asked = TODAY, {}, []

    def publish(name, sha, read, update, *off):  # off — номери годин без світла 29.12
        hours = {str(h): "no" if h in off else "yes" for h in range(1, 25)}
        repos[name] = sha * 40, read, {
            # перше дзеркало міняє lastUpdated лише разом із графіком, друге — щоразу, як читає сайт
            "lastUpdated": "2026-12-29T14:51:05Z" if name == team else B.stamp(read).isoformat(),
            "attention": None, "fact": {"update": update, "data": {"1798495200": {"GPV4.2": hours}}}}

    async def get_text(url):
        asked.append(url)
        if url == B.SPARE:
            return page
        name = next(n for n in B.MIRRORS if n in url)
        if name not in repos:
            raise OSError("GitHub не відповідає")
        sha, read, data = repos[name]
        if "info/refs" in url:
            return f"001e# service=git-upload-pack\n00000155{sha} HEAD\0multi_ack"
        assert f"/{sha}/" in url, "файл треба брати за номером коміту: …/main/… лежить у кеші 5 хв"
        return f"| [Одеська область](images/odesa/) | {read} | 100 | 0 | ✅ Без змін |" if url.endswith("STATUS.md") else B.json.dumps(data)
    B.get_text = get_text
    reset()
    B.synced = None
    # Відповідає лише основне дзеркало. Графік не змінювався 4 години, але воно живе, і дані не застарілі
    publish(team, "a", "29.12.2026 20:05:53", "29.12.2026 16:44", 11)
    at(T(20, 9, d=29))
    await B.sync()
    assert B.source == "ДТЕК, 29.12 16:44" and "10:00–11:00" in news()[0]
    assert B.SPARE not in asked and not B.stale_note()
    publish(copy, "a", "29.12.2026 20:06:11", "29.12.2026 16:44", 11)
    at(T(20, 10, d=29))
    await B.sync()
    asked.clear()
    at(T(20, 11, d=29))
    await B.sync()
    assert len(asked) == 2 and news() == []  # нових комітів немає, файли вдруге не качаємо

    # Копія опублікувала новий графік першою, а основне дзеркало прочитало сайт пізніше, але ще зі старим
    publish(copy, "b", "29.12.2026 20:12:10", "29.12.2026 20:11", 22, 23)
    publish(team, "c", "29.12.2026 20:13:00", "29.12.2026 16:44", 11)
    at(T(20, 13, d=29))
    await B.sync()
    out = news()
    assert len(out) == 1 and "21:00–23:00" in out[0] and B.source == "ДТЕК, 29.12 20:11"
    publish(team, "d", "29.12.2026 20:15:00", "29.12.2026 20:11", 22, 23)
    at(T(20, 16, d=29))
    await B.sync()
    assert news() == []

    # GitHub на мить не відповідає: чекаємо, а не стрибаємо на запасне джерело
    kept = dict(repos)
    repos.clear()
    at(T(20, 18, d=29))
    await B.sync()
    assert news() == [] and B.SPARE not in asked
    repos.update(kept)

    # 29.12 після 20:05 дзеркала не бачили сайт, а графік на 30.12 був лише на svitlo.live
    at(T(2, 0, d=30))
    await B.sync()
    assert B.source == "svitlo.live, 30.12 02:00" and "17:30–21:00" in news()[0] and not B.stale_note()
    at(T(2, 1, d=30))
    await B.sync()
    assert asked.count(B.SPARE) == 1 and news() == []  # чужий сайт не смикаємо щохвилини
    # «Завтра світло всім» о 20:30 може бути порожньою заготовкою, а о 22:30 це вже графік
    page += spare_page("31.12.2026", *["on"] * 24)
    at(T(20, 30, d=30))
    await B.sync()
    assert news() == []
    at(T(22, 30, d=30))
    await B.sync()
    assert "графік на завтра" in news()[0]
    # Обидва мовчать: власник дізнається один раз
    page = "порожньо"
    for h in (0, 2, 3):
        at(T(h, 0, d=31))
        await B.sync()
        await B.watch_sources()
    out = news()
    assert len(out) == 1 and "Графік не оновлюється" in out[0] and B.stale_note()


async def relay():
    """Серверу Render svitlo.live не відповідає: сторінку на прохання бота передає Raspberry Pi."""
    async def refused(url):
        raise OSError("403")
    B.get_text = refused
    reset(last_beat=T(1, 59, d=30))
    at(T(2, 0, d=30))
    await B.sync()
    assert B.spare_wanted and news() == [] and "збій" in (await B.health(None)).text
    assert await beat(T(2, 0, 5, d=30), boot=T(1)) == "ok, schedule"
    post = lambda page, key="key": B.beat(Request(page=page, key=key))
    assert (await post(TODAY, key="чужий")).status == 401 and (await post("<html>403</html>")).status == 422 and news() == []
    assert (await post(TODAY)).text == "ok" and "17:30–21:00" in news()[0]
    assert B.source == "svitlo.live, 30.12 02:00" and "збій" not in (await B.health(None)).text
    assert await beat(T(2, 1, d=30), boot=T(1)) == "ok"  # щойно отримали, ще раз не просимо
    assert await beat(T(2, 3, d=30), boot=T(1)) == "ok, schedule"
    # 30.12 о 2:41 бот після перезапуску одразу поскаржився власнику, а графік отримав за кілька секунд
    B.started, B.synced = T(2, 41, d=30), T(20, 6, d=29)
    at(T(2, 42, d=30))
    await B.watch_sources()
    assert news() == []
    at(T(2, 52, d=30))  # а якщо графіка так і немає, скаржиться
    await B.watch_sources()
    assert "Графік не оновлюється</b> з 29.12 20:06" in news()[0]
    B.spare_wanted = False  # дзеркала ожили
    assert await beat(T(2, 5, d=30), boot=T(1)) == "ok" and (await post(TODAY)).text == "not needed"


async def main():
    for test in (reminders, owner, sensor, banners, sources, relay):
        await test()
    print("ok")

asyncio.run(main())
