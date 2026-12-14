"""Картинки бота: SVG-рядок → PNG через resvg. Мотив один: у будинку 24 вікна, по одному на годину."""
import random
from datetime import date, datetime, timedelta
from pathlib import Path

import font_manrope
import resvg_py

from dtek import MONTHS, WD, clock, diff, dur, human, outages, spans

CITY = "Подільськ"
FONTS = [str(Path(font_manrope.__file__).parent / "files" / f"Manrope-{w}.ttf")
         for w in ("Medium", "Bold", "ExtraBold")]

LIGHT, DARK, MAYBE = "#FFC247", "#5B63B8", "#8A8FB5"
ADDED, REMOVED = "#17A9B8", "#F2545B"  # світла додали / забрали; розрізняються й при дальтонізмі
INK, MUTED, WALL, HOLE = "#FFFFFF", "#AEB5DC", "#2A3168", "#151A40"
FILL = {"1": LIGHT, "0": "url(#off)", "?": MAYBE}

DEFS = f"""<defs>
<linearGradient id="sky" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#0A0E2A"/><stop offset="1" stop-color="#1C2159"/></linearGradient>
<radialGradient id="halo"><stop offset="0" stop-color="{LIGHT}" stop-opacity=".28"/><stop offset="1" stop-color="{LIGHT}" stop-opacity="0"/></radialGradient>
<radialGradient id="siren"><stop offset="0" stop-color="{REMOVED}" stop-opacity=".6"/><stop offset="1" stop-color="{REMOVED}" stop-opacity="0"/></radialGradient>
<pattern id="off" width="14" height="14" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="14" height="14" fill="{DARK}"/><rect width="5" height="14" fill="#4A519F"/></pattern>
</defs>"""


def esc(s) -> str:
    return str(s).replace("&", "&amp;").replace("<", "&lt;")


def text(x, y, s, size, fill=INK, weight=700, anchor="start") -> str:
    return (f'<text x="{x:.1f}" y="{y:.1f}" font-family="Manrope" font-size="{size}" font-weight="{weight}" '
            f'fill="{fill}" text-anchor="{anchor}">{esc(s)}</text>')


def rect(x, y, w, h, fill, r=0, extra="") -> str:
    return f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="{r}" fill="{fill}" {extra}/>'


def page(h: int, body: list[str], seed: int, sky: int = 210) -> str:
    rnd = random.Random(seed)
    spots = [(rnd.randrange(1080), rnd.randrange(sky)) for _ in range(sky // 4)]
    stars = "".join(f'<circle cx="{x}" cy="{y}" r="{rnd.choice((1, 1.5, 2.2))}" fill="#fff" opacity="{rnd.uniform(.15, .6):.2f}"/>'
                    for x, y in spots if not (x < 620 and 40 < y < 420 or x > 790 and 55 < y < 140))  # не поверх заголовка й черги
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="1080" height="{h}" viewBox="0 0 1080 {h}">{DEFS}'
            f'{rect(0, 0, 1080, h, "url(#sky)")}{stars}{"".join(body)}</svg>')


def png(svg: str) -> bytes:
    return bytes(resvg_py.svg_to_bytes(svg_string=svg, skip_system_fonts=True, font_files=FONTS, font_family="Manrope"))


def header(title: str, sub: str, queue: str) -> list[str]:
    return [text(64, 118, title, 72, weight=800), text(66, 168, sub, 32, MUTED, 500),
            rect(804, 66, 212, 64, "#FFFFFF", 32, 'fill-opacity=".1"'),
            text(910, 109, f"Черга {queue}", 32, anchor="middle")]


def footer(y: int, updated: str) -> list[str]:
    return [text(64, y, CITY, 26, MUTED, 500),
            text(1016, y, f"ДТЕК, {updated}" if updated else "за графіком ДТЕК", 26, MUTED, 500, "end")]


def house(x, y, w, h, cols, slots: str | None) -> str:
    """Панелька: вікно = година. Півгодини світла = пів вікна. slots=None → графіка немає."""
    rows = 24 // cols
    gap = w * .055
    ww, wh = (w - gap * (cols + 1)) / cols, (h - gap * (rows + 1)) / rows
    out = [rect(x + w * .68, y - h * .09, w * .12, h * .1, WALL), rect(x - 4, y - 5, w + 8, 10, "#3A4286", 3),
           rect(x, y, w, h, WALL, 4, "" if slots else 'fill-opacity=".45"')]
    for i in range(24):
        wx, wy = x + gap + i % cols * (ww + gap), y + gap + i // cols * (wh + gap)
        out.append(rect(wx, wy, ww, wh, HOLE, 3, "" if slots else 'fill-opacity=".5"'))
        for half, c in enumerate(slots[i * 2:i * 2 + 2] if slots else ""):
            if c != "0":
                same = slots[i * 2] == slots[i * 2 + 1]
                if not (same and half):
                    out.append(rect(wx + half * ww / 2, wy, ww if same else ww / 2, wh, FILL[c], 3))
    return "".join(out)


def table(slots: str, y: float, strip: list[tuple[float, float, str]], now: datetime | None) -> list[str]:
    """Години в ряд, як на сайті ДТЕК. strip — тонка смуга під ними: (від, до, колір) у півгодинах."""
    x0, w, head, cell = 64, 952 / 24, 104, 112
    top = y + head
    b = [f'<clipPath id="tbl"><rect x="{x0}" y="{y}" width="952" height="{head + cell}" rx="18"/></clipPath><g clip-path="url(#tbl)">',
         rect(x0, y, 952, head, "#FFFFFF", 0, 'fill-opacity=".1"')]
    b += [rect(x0 + s * w / 2, top, (e - s) * w / 2, cell, FILL[ch]) for ch in "10?" for s, e in spans(c == ch for c in slots)]
    b += [rect(x0 + h * w - 1, y, 2, head + cell, HOLE) for h in range(1, 24)] + ["</g>"]
    for h in range(24):
        cx, current = x0 + (h + .5) * w, now and now.hour == h
        b.append(f'<g transform="translate({cx + 8:.1f} {y + head / 2}) rotate(-90)">'
                 + text(0, 0, f"{h:02}-{h + 1:02}", 25, LIGHT if current else INK, 800 if current else 700, "middle") + "</g>")
        if slots[h * 2:h * 2 + 2] == "00":
            b.append(f'<g transform="translate({cx:.1f} {top + cell / 2})"><path d="M4 -24L-12 4H-2L-5 24L12 -6H2L8 -24Z" fill="#fff"/>'
                     f'<path d="M-15 -17L15 17" stroke="{DARK}" stroke-width="7"/><path d="M-15 -17L15 17" stroke="#fff" stroke-width="3" stroke-linecap="round"/></g>')
    b += [rect(x0 + s * w / 2, top + cell + 10, max(2, (e - s) * w / 2 - 1), 20, color, 4) for s, e, color in strip]
    if now:
        x = x0 + (now.hour * 60 + now.minute) / 1440 * 952
        b.append(f'<rect x="{x - 4:.1f}" y="{top - 10}" width="8" height="{cell + 20}" rx="4" fill="#fff" stroke="{HOLE}" stroke-width="3"/>')
    return b


def chips(items: list[tuple[str, str, str]], y: float, style: str) -> list[str]:
    """Плашки (підпис, дрібний текст, колір риски) по три в ряд; понад шість не влізе, решта є в підписі."""
    if len(items) > 6:
        items = items[:5] + [(f"ще {len(items) - 5}", "у підписі", MUTED)]
    b = []
    for n, (label, sub, color) in enumerate(items):
        x, yy = 64 + n % 3 * 324, y + n // 3 * 96
        b += [rect(x, yy, 304, 84, "#FFFFFF", 20, style), rect(x + 18, yy + 18, 8, 48, color, 4),
              text(x + 42, yy + 39, label, 31, weight=800), text(x + 42, yy + 69, sub, 23, MUTED, 500)]
    return b


def chips_height(n: int) -> int:
    return (min(n, 6) + 2) // 3 * 96 - 12


def day_svg(title: str, day: date, slots: str, queue: str, updated: str = "", old: str | None = None,
            now: datetime | None = None, state: tuple | None = None, warning: str = "",
            fact: str = "", live: bool | None = None) -> str:
    """fact — доба за датчиком (dtek.fact_day), live — чи є світло просто зараз; без датчика порожні."""
    top = 284 if warning else 216
    b = header(title, human(day), queue)
    if warning:
        b += [rect(64, 196, 952, 56, REMOVED, 28), text(540, 234, warning, 27, anchor="middle")]
    lit = slots.count("1")
    b += [f'<circle cx="199" cy="{top + 110}" r="260" fill="url(#halo)" opacity="{lit / 48:.2f}"/>', house(68, top + 22, 262, 190, 6, slots)]
    if now and state:
        on, until = state
        planned, on = on, on if live is None else live
        small = f"до {until:%H:%M}" if until else "до кінця доби"
        if until and until.date() != day:
            small += " завтра"
        if on != planned:
            small = "поза графіком"
        b += [text(384, top + 92, "Світло є" if on else "Світла немає", 66, weight=800), text(386, top + 148, small, 42, LIGHT if on else MUTED),
              text(386, top + 196, f"{'за графіком' if live is None else 'наживо'}, {now:%H:%M}", 27, MUTED, 500)]
    else:
        b += [text(384, top + 110, dur(lit), 66, weight=800), text(386, top + 162, "зі світлом", 38, MUTED, 500)]

    plus, minus = diff(old, slots) if old else ([], [])
    if plus or minus:
        strip = [(s, e, ADDED) for s, e in plus] + [(s, e, REMOVED) for s, e in minus]
    else:
        strip = [(s / 30, e / 30, color) for ch, color in (("1", LIGHT), ("0", DARK)) for s, e in spans(c == ch for c in fact)]
    b += table(slots, top + 252, strip, now)

    y = top + 252 + 216 + (78 if strip else 54)
    out = outages(slots)
    if plus or minus:
        b += [rect(64, y - 24, 30, 30, ADDED, 8), text(106, y + 2, "світло додали", 28, MUTED, 500),
              rect(350, y - 24, 30, 30, REMOVED, 8), text(392, y + 2, "світло забрали", 28, MUTED, 500)]
    else:
        b += [rect(64, y - 24, 30, 30, LIGHT, 8), text(106, y + 2, f"зі світлом {dur(lit)}", 28),
              rect(470, y - 24, 30, 30, "url(#off)", 8), text(512, y + 2, f"без світла {dur(48 - lit)}", 28)]
    y += 32
    if not out:
        b += [rect(64, y, 952, 100, LIGHT, 24), text(540, y + 65, "Без відключень увесь день", 42, "#1A1F4D", 800, "middle")]
    maybe = {o: "?" in slots[o[0]:o[1]] for o in out}
    b += chips([(f"{clock(s)} – {clock(e)}", dur(e - s) + (", можливо" if m else ""), MAYBE if m else DARK)
                for (s, e), m in maybe.items()], y, 'fill-opacity=".09"')
    y += chips_height(len(out)) if out else 100

    if fact.strip():
        real, known = spans(c == "0" for c in fact), len(fact.rstrip())
        since = len(fact) - len(fact.lstrip())
        head = f"Насправді без світла {dur(fact.count('0') / 30)}" if real else "Насправді світло не зникало"
        b.append(text(64, y + 54, head, 28))
        if since:
            b.append(text(1016, y + 54, f"датчик працює з {clock(since / 30)}", 23, MUTED, 500, "end"))
        # останнє відключення, що триває, ще не має кінця
        b += chips([(f"з {clock(s / 30)}" if live is False and e == known else f"{clock(s / 30)} – {clock(e / 30)}",
                     dur((e - s) / 30), DARK) for s, e in real], y + 78,
                   f'fill-opacity="0" stroke="{MUTED}" stroke-opacity=".45" stroke-width="2"')
        y += 78 + chips_height(len(real)) if real else 60
    h = round(y + 92)
    return page(h, b + footer(h - 32, updated), day.toordinal())


def week_stats(days: dict[date, str], monday: date) -> dict:
    """Статистика за відомі дні тижня. Відключення через північ рахується як одне."""
    week = [days.get(monday + timedelta(i)) for i in range(7)]
    known = [s for s in week if s]
    line = "".join(s or "x" * 48 for s in week)
    runs = spans(c in "0?" for c in line)
    longest = max(runs, key=lambda r: r[1] - r[0], default=None)
    prev = [(s, days[p]) for i, s in enumerate(week) if s and (p := monday + timedelta(i - 7)) in days]
    return {"known": len(known), "avg": sum(s.count("1") for s in known) / len(known) if known else 0,
            "count": len(runs), "longest": longest[1] - longest[0] if longest else 0,
            "longest_day": monday + timedelta(longest[0] // 48) if longest else None,
            # порівнюємо лише ті дні, що відомі в обох тижнях
            "vs_prev": sum(a.count("1") - b.count("1") for a, b in prev) if prev else None}


def week_svg(days: dict[date, str], monday: date, today: date, queue: str, updated: str = "",
             facts: dict[date, str] | None = None) -> str:
    facts = facts or {}
    sunday = monday + timedelta(6)
    title = (f"{monday.day}–{sunday.day} {MONTHS[sunday.month - 1]}" if monday.month == sunday.month else
             f"{monday.day} {MONTHS[monday.month - 1]} – {sunday.day} {MONTHS[sunday.month - 1]}")
    b = header("Тиждень", title, queue)

    ground = 520
    b.append(rect(0, ground, 1080, 6, "#3A4286"))
    for i in range(7):
        d = monday + timedelta(i)
        s = days.get(d)
        h = 218 + (i * 37 % 4) * 12
        x = 64 + i * 138
        if s:
            b.append(f'<ellipse cx="{x + 62}" cy="{ground - h / 2}" rx="125" ry="170" fill="url(#halo)" opacity="{s.count("1") / 48:.2f}"/>')
    for i in range(7):
        d = monday + timedelta(i)
        s = days.get(d)
        h = 218 + (i * 37 % 4) * 12
        x = 64 + i * 138
        b.append(house(x, ground - h, 124, h, 4, s))
        if s:
            b.append(text(x + 62, ground - h - 34, f"{s.count('1') // 2}{'½' * (s.count('1') % 2)} год", 27, weight=800, anchor="middle"))
        if d == today:
            b.append(rect(x + 14, ground + 18, 96, 42, LIGHT, 21))
        b.append(text(x + 62, ground + 49, WD[i], 28, "#1A1F4D" if d == today else MUTED, 800, "middle"))

    x0, w, top = 168, 848, 654
    for h in range(0, 25, 4):
        x = x0 + w * h / 24
        b += [text(x, top - 18, h, 24, MUTED, 500, "middle"), rect(x - 1, top, 2, 448, "#FFFFFF", 0, 'fill-opacity=".14"')]
    for i in range(7):
        d = monday + timedelta(i)
        s = days.get(d)
        y = top + 10 + i * 63
        b.append(text(64, y + 34, f"{WD[i]} {d.day}", 28, LIGHT if d == today else INK if s else MUTED, 800 if d == today else 700))
        if not s:
            b += [rect(x0, y, w, 48, "none", 10, f'stroke="{MUTED}" stroke-opacity=".35" stroke-width="2" stroke-dasharray="8 8"'),
                  text(x0 + w / 2, y + 33, "графіка ще немає" if d >= today else "немає даних", 24, MUTED, 500, "middle")]
            continue
        fact = facts.get(d, "").strip()
        for ch in "10?":
            for a, e in spans(c == ch for c in s):
                b.append(rect(x0 + w * a / 48 + 1, y, w * (e - a) / 48 - 2, 30 if fact else 48, FILL[ch], 7))
        for ch, color in (("1", LIGHT), ("0", DARK)) if fact else ():
            for a, e in spans(c == ch for c in facts[d]):
                b.append(rect(x0 + w * a / 1440 + 1, y + 35, max(2, w * (e - a) / 1440 - 2), 13, color, 4))

    st = week_stats(days, monday)
    y = 1132
    tiles = [("у середньому зі світлом", f"{dur(round(st['avg']))}"),
             (f"найдовше без світла{', ' + WD[st['longest_day'].weekday()] if st['longest_day'] else ''}", dur(st["longest"])),
             ("відключень за тиждень", str(st["count"]))]
    for n, (label, value) in enumerate(tiles):
        x = 64 + n * 324
        b += [rect(x, y, 304, 118, "#FFFFFF", 20, 'fill-opacity=".09"'), text(x + 22, y + 56, value, 38, weight=800),
              text(x + 22, y + 92, label, 21, MUTED, 500)]
    b += [rect(64, 1270, 22, 22, LIGHT, 6), text(96, 1290, "світло за графіком", 23, MUTED, 500),
          rect(350, 1270, 22, 22, "url(#off)", 6), text(382, 1290, "відключення", 23, MUTED, 500),
          text(1016, 1290, "тонка смуга = факт" if any(f.strip() for f in facts.values()) else "вікно = година", 23, MUTED, 500, "end")]
    if any("?" in days.get(monday + timedelta(i), "") for i in range(7)):
        b += [rect(570, 1270, 22, 22, MAYBE, 6), text(602, 1290, "можливо", 23, MUTED, 500)]
    return page(1350, b + footer(1328, updated), monday.toordinal())


def alert_svg(title: str, sub: str, kind: str, good: bool, queue: str) -> str:
    """Картка про тип відключень. kind — з dtek.KINDS."""
    color = ADDED if good else REMOVED if kind in ("emergency", "special") else LIGHT
    glow = "halo" if good or kind not in ("emergency", "special", "accident") else "siren"
    slots = "1" * 48 if good else "".join("11" if i % 5 in (0, 3) else "00" for i in range(24)) if kind in ("stabil", "limit") else "0" * 22 + "11" + "0" * 24
    words, lines = title.split(), [""]
    for wd in words:  # перенос за кількістю літер: назви короткі й відомі наперед
        if len(lines[-1]) + len(wd) > 17 and lines[-1]:
            lines.append("")
        lines[-1] = f"{lines[-1]} {wd}".strip()
    b = [f'<ellipse cx="830" cy="350" rx="420" ry="420" fill="url(#{glow})"/>', rect(0, 600, 1080, 6, "#3A4286"),
         house(680, 262, 300, 338, 4, slots)]
    if glow == "siren":
        b += [rect(752, 222, 60, 34, REMOVED, 12), f'<circle cx="782" cy="232" r="120" fill="url(#siren)"/>']
    b += [rect(64, 72, 96, 12, color, 6), *(text(64, 168 + i * 74, ln, 62, weight=800) for i, ln in enumerate(lines)),
          text(66, 168 + len(lines) * 74, sub, 32, MUTED, 500), text(64, 662, CITY, 26, MUTED, 500),
          text(1016, 662, f"Черга {queue}", 26, MUTED, 500, "end")]
    return page(700, b, len(title), 560)
