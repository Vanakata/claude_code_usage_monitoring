#!/usr/bin/env python
"""Споделена render логика за двата transport-а (Turing serial / SmallTV HTTP).

Тук живеят НЕзависимите от transport-а неща: цветове, threshold-и, форматиране,
segmented bar рисуване (PIL), label на модела, и пълен 240x240 кадър за SmallTV.

Turing (display.py) ползва helper-ите тук + инкрементален serial draw (за да не
насича). SmallTV (display_smalltv.py) рендира пълен PIL кадър и го праща като JPEG.
Данните идват от ccusage_client / usage_client (споделени и за двата).
"""
from __future__ import annotations

import calendar as _calmod
import math
import os
import re
from datetime import datetime, timezone
from functools import lru_cache

import numpy as np
from PIL import Image, ImageChops, ImageDraw, ImageFont

import ccusage_client as cc
import session_client as sc
import usage_client as uc

# --- Цветове (общи) ---
WHITE = (235, 235, 235)
DIM = (150, 150, 150)
GREEN = (0, 220, 90)
AMBER = (240, 180, 0)
RED = (235, 60, 60)
MODEL = (120, 235, 160)
EMPTY_CELL = (35, 80, 50)  # контур на празна клетка в segmented bar

# --- Шрифтове (от драйвер либ-а; cwd-независими) ---
_HERE = os.path.dirname(os.path.abspath(__file__))
_F = os.path.join(_HERE, "turing-smart-screen-python", "res", "fonts", "roboto-mono")
FONT_BOLD = os.path.join(_F, "RobotoMono-Bold.ttf")
FONT_REG = os.path.join(_F, "RobotoMono-Regular.ttf")


def bar_color(pct) -> tuple:
    """Зелено < 70%, кехлибар < 90%, червено иначе."""
    if pct is None:
        return DIM
    if pct >= 90:
        return RED
    if pct >= 70:
        return AMBER
    return GREEN


def model_label(models) -> str:
    """['claude-opus-4-8'] -> 'Opus 4.8'. При няколко — най-силния (opus>sonnet>haiku).

    При равенство (opus-4-7 + opus-4-8) не зависи от реда на ccusage: display.py
    сравнява етикета за пълен кадър и иначе би мигал всеки тик.
    """
    if not models:
        return "--"
    rank = {"opus": 0, "sonnet": 1, "haiku": 2}
    top = min(sorted(models, reverse=True),
              key=lambda m: next((v for k, v in rank.items() if k in m), 9))
    fam = next((k for k in rank if k in top), None)
    nums = re.findall(r"\d+", top)
    if fam and len(nums) >= 2:
        return f"{fam.capitalize()} {nums[0]}.{nums[1]}"
    return top


def draw_segmented(draw: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int,
                   pct, color, cells: int = 14, gap: int = 4, radius: int = 3) -> None:
    """Рисува segmented bar (дискретни клетки) върху ImageDraw на абсолютни (x,y).

    Пълните клетки са плътен цвят, празните — тънък контур (фонът прозира).
    Споделя се от Turing (върху bg crop) и SmallTV (върху пълния кадър).
    """
    p = max(0.0, min(100.0, pct)) if pct is not None else 0.0
    filled = int(round(p / 100.0 * cells))
    cw = (w - gap * (cells - 1)) / cells
    for i in range(cells):
        cx0 = x + int(round(i * (cw + gap)))
        cx1 = cx0 + int(round(cw))
        box = [cx0, y, cx1, y + h - 1]
        if i < filled:
            draw.rounded_rectangle(box, radius=radius, fill=color)
        else:
            draw.rounded_rectangle(box, radius=radius, outline=EMPTY_CELL, width=1)


_FONTS = {}


def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    key = (path, size)
    if key not in _FONTS:
        _FONTS[key] = ImageFont.truetype(path, size)
    return _FONTS[key]


# --- Dashboard тема „Midnight glow": градиентен фон + мек ореол зад пръстените ---
_PALETTES = {
    "light": dict(bg_top=(246, 247, 253), bg_bottom=(226, 231, 246),
                  glow=(255, 255, 255), glow_alpha=0.9,
                  hdr=(232, 236, 250), card=(255, 255, 255), border=(216, 222, 240),
                  divider=(214, 220, 238), txt=(28, 34, 66), muted=(112, 121, 152),
                  track=(222, 227, 243), teal=(22, 150, 168), amber=(228, 148, 38),
                  red=(220, 78, 92), accent=(108, 86, 214)),
    "dark": dict(bg_top=(13, 17, 32), bg_bottom=(7, 9, 18),
                 glow=(44, 62, 120), glow_alpha=0.7,
                 hdr=(18, 23, 42), card=(21, 27, 47), border=(36, 46, 80),
                 divider=(30, 38, 66), txt=(228, 234, 248), muted=(132, 144, 180),
                 track=(33, 41, 70), teal=(84, 212, 200), amber=(247, 188, 84),
                 red=(240, 102, 112), accent=(164, 144, 255)),
}


def _palette_key(mode: str) -> str:
    return "light" if mode == "light" else "dark"


def _apply_theme(mode: str) -> None:
    """Сетва цветовете на палитрата (light / dark)."""
    global DB_BG, CARD, NAVY, TXT, HEADER_TXT, DB_AMBER, TEAL, MUTED, RING_TRACK, DB_RED
    global CARD_BORDER, DIVIDER, ACCENT
    p = _PALETTES[_palette_key(mode)]
    DB_BG, CARD, NAVY, TXT, HEADER_TXT = p["bg_top"], p["card"], p["hdr"], p["txt"], p["txt"]
    DB_AMBER, TEAL, MUTED, RING_TRACK, DB_RED = (p["amber"], p["teal"], p["muted"],
                                                 p["track"], p["red"])
    CARD_BORDER, DIVIDER, ACCENT = p["border"], p["divider"], p["accent"]


_apply_theme("dark")


_BAYER4 = np.array([[0, 8, 2, 10], [12, 4, 14, 6], [3, 11, 1, 9], [15, 7, 13, 5]])
_RGB565_STEP = np.array([8, 4, 8])


# Ореолът: (център x, център y, полуос x, полуос y) като дял от кадъра. Big — зад
# лявата колона с пръстените; small — в средата, където са и calm, и focus пръстените.
_GLOW_BIG = (0.31, 0.58, 0.53, 0.78)
_GLOW_SMALL = (0.45, 0.58, 0.72, 0.8)


@lru_cache(maxsize=8)
def _background(mode: str, w: int, h: int) -> Image.Image:
    """Фонът на кадъра: вертикален градиент + ореол (елипса) зад пръстените.

    Turing-ът праща кадъра като RGB565 с отрязване (r>>3, g>>2, b>>3), което прави
    плавния тъмен градиент на ивици — затова ordered dither до 565 нивата. Стойностите
    са кратни на стъпката: отрязването на дисплея не ги пипа и preview-то е като екрана.
    Small (SmallTV) е БЕЗ dither: кадърът минава през JPEG (4:2:0), който не пази
    кратните на 565 стойности и размазва шарката — тя само уголемява файла, т.е. повече
    flash сектори на всеки push. Плавният градиент компресира по-добре.
    Кешира се (викат го и кадрите на sweep/pulse) — копирай преди рисуване.
    """
    p = _PALETTES[_palette_key(mode)]
    yy, xx = np.mgrid[0:h, 0:w] + 0.5
    top, bottom, glow = (np.array(p[k], dtype=float) for k in ("bg_top", "bg_bottom", "glow"))
    rgb = top + (bottom - top) * (yy / h)[..., None]
    big = w >= 400
    gx, gy, ax, ay = _GLOW_BIG if big else _GLOW_SMALL
    dist = np.hypot((xx - gx * w) / (ax * w), (yy - gy * h) / (ay * h))
    rgb += (glow - rgb) * (np.clip(1 - dist, 0, 1) * p["glow_alpha"])[..., None]
    if not big:
        return Image.fromarray(np.clip(np.rint(rgb), 0, 255).astype(np.uint8))
    thr = (_BAYER4[yy.astype(int) % 4, xx.astype(int) % 4] + 0.5) / 16
    q = np.floor(rgb / _RGB565_STEP + thr[..., None]) * _RGB565_STEP
    return Image.fromarray(np.minimum(q, 256 - _RGB565_STEP).astype(np.uint8))


def _card(d, box) -> None:
    d.rounded_rectangle(box, radius=12, fill=CARD, outline=CARD_BORDER, width=1)


_J2000 = datetime(2000, 1, 1, 12, tzinfo=timezone.utc)
# Изгрев/залез = центърът на диска е 0.833° под хоризонта (рефракция + радиус на диска).
_SUN_HORIZON_DEG = -0.833


def _sun_altitude(when: datetime, lat: float, lon: float) -> float:
    """Височина на слънцето в градуси (USNO приближение, ~1' точност). lon: изток +."""
    d = (when - _J2000).total_seconds() / 86400
    g = math.radians(357.529 + 0.98560028 * d)
    q = 280.459 + 0.98564736 * d
    lam = math.radians(q + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    eps = math.radians(23.439 - 0.00000036 * d)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    hour_angle = math.radians(280.46061837 + 360.98564736629 * d + lon) - ra
    phi = math.radians(lat)
    return math.degrees(math.asin(math.sin(phi) * math.sin(dec)
                                  + math.cos(phi) * math.cos(dec) * math.cos(hour_angle)))


def theme_for_now() -> str:
    """Активна тема: env CLAUDE_USAGE_THEME=light|dark|auto (default auto).

    Auto: светло, докато слънцето е над хоризонта в CLAUDE_USAGE_LAT/_LON (default София).
    """
    mode = os.environ.get("CLAUDE_USAGE_THEME", "auto").lower()
    if mode in ("light", "dark"):
        return mode
    lat = float(os.environ.get("CLAUDE_USAGE_LAT", "42.70"))
    lon = float(os.environ.get("CLAUDE_USAGE_LON", "23.32"))
    up = _sun_altitude(datetime.now(timezone.utc), lat, lon) > _SUN_HORIZON_DEG
    return "light" if up else "dark"


ALARM_PCT = int(os.environ.get("CLAUDE_USAGE_ALARM_PCT", "95"))  # праг за аларма

# 429 ритъмът нормално държи /usage до ~3 мин стар; кешът се ползва до 12h, а кадърът
# изглежда еднакво свеж. Над този праг header-ът казва колко са стари процентите.
STALE_SHOW_MIN = 5


def usage_age_label(usage):
    """'14m' / '1h05m' / '1d 3h' — възрастта на /usage, ако е над STALE_SHOW_MIN; иначе None."""
    if usage is None:
        return None
    age = datetime.now(timezone.utc) - usage.generated_at
    mins = int(age.total_seconds() // 60)
    if mins < STALE_SHOW_MIN:
        return None
    return f"{mins}m" if mins < 60 else uc._fmt_delta(age)

# --- Focus mode thresholds (hysteresis — enter > exit за да не мига при осцилация) ---
# Когато метрика прекоси ENTER, Turing сменя на focus layout за тая метрика.
# Остава там докато не падне под EXIT. Приоритет: 5H > CTX > WK (5H е най-критичен
# → ratelimit = работа спира; CTX е бавен → recoverable с /compact; WK е дълъг хоризонт).
FOCUS_5H_ENTER = int(os.environ.get("CLAUDE_USAGE_FOCUS_5H_ENTER", "85"))
FOCUS_5H_EXIT = int(os.environ.get("CLAUDE_USAGE_FOCUS_5H_EXIT", "80"))
FOCUS_WK_ENTER = int(os.environ.get("CLAUDE_USAGE_FOCUS_WK_ENTER", "85"))
FOCUS_WK_EXIT = int(os.environ.get("CLAUDE_USAGE_FOCUS_WK_EXIT", "80"))
# Focus ENTER/EXIT дериват от sc.CTX_WARN (където проговаря hook-ът).
# Default: ENTER е 50K под WARN (вижда се още преди hook-ът да проговори),
# EXIT е още 50K по-ниско за hysteresis buffer. Env override-ват директно, а
# ctx_focus_band ги сваля под LIMIT на сесията.
FOCUS_CTX_ENTER = int(os.environ.get("CLAUDE_USAGE_FOCUS_CTX_ENTER", "0")) \
                  or max(50_000, sc.CTX_WARN - 50_000)
FOCUS_CTX_EXIT = int(os.environ.get("CLAUDE_USAGE_FOCUS_CTX_EXIT", "0")) \
                 or max(30_000, sc.CTX_WARN - 100_000)


def ctx_focus_band(session) -> tuple:
    """(ENTER, EXIT) на CTX focus за сесията. Модел, който компактира преди WARN (200K
    контекст, малък /autocompact), иначе стига LIMIT в calm и HANDOFF NOW не се вижда.
    Floor-ът е на сваления праг: без него при малък прозорец EXIT е под контекста след
    компакцията и focus-ът не излиза."""
    limit = sc.ctx_limit(session)
    return (min(FOCUS_CTX_ENTER, max(50_000, limit - 50_000)),
            min(FOCUS_CTX_EXIT, max(30_000, limit - 100_000)))


def pick_focus_mode(usage, session, prev_mode):
    """Hysteresis избор на focus mode. Връща "5h" | "wk" | "ctx" | None (calm).

    Приоритет при няколко active: 5H > CTX > WK. Hysteresis: enter над ENTER,
    стои докато падне под EXIT. prev_mode се ползва за exit-прага (ако вече си в
    тоя mode, EXIT е активен; иначе ENTER).
    """
    fh = usage.five_hour.utilization if (usage and usage.five_hour) else None
    wk = usage.seven_day.utilization if (usage and usage.seven_day) else None
    ctx = session.tokens if session else None

    def _hits(val, enter, exit_, is_prev):
        if val is None:
            return False
        return val >= (exit_ if is_prev else enter)

    if _hits(fh, FOCUS_5H_ENTER, FOCUS_5H_EXIT, prev_mode == "5h"):
        return "5h"
    if _hits(ctx, *ctx_focus_band(session), prev_mode == "ctx"):
        return "ctx"
    if _hits(wk, FOCUS_WK_ENTER, FOCUS_WK_EXIT, prev_mode == "wk"):
        return "wk"
    return None


def alarm_breaches(usage):
    """Списък с пробитите прозорци, напр. ['5H 98%', 'WK 96%']. Празен -> няма аларма."""
    out = []
    if usage:
        if usage.five_hour and usage.five_hour.utilization >= ALARM_PCT:
            out.append(f"5H {usage.five_hour.utilization:.0f}%")
        if usage.seven_day and usage.seven_day.utilization >= ALARM_PCT:
            out.append(f"WK {usage.seven_day.utilization:.0f}%")
    return out


def _warn_tri(d, cx, cy, s, col=(255, 255, 255)):
    """Малък триъгълник-предупреждение с удивителна."""
    d.polygon([(cx, cy - s), (cx - s, cy + s), (cx + s, cy + s)], outline=col, width=2)
    d.line([(cx, cy - s + 4), (cx, cy + s - 5)], fill=col, width=2)
    d.ellipse([cx - 1, cy + s - 4, cx + 1, cy + s - 2], fill=col)


def _ring_color(pct) -> tuple:
    """Тийл < 70%, кехлибар < 90%, червено иначе (dashboard палитра)."""
    if pct is None:
        return RING_TRACK
    if pct >= 90:
        return DB_RED
    if pct >= 70:
        return DB_AMBER
    return TEAL


# Anti-aliasing на пръстените: PIL arc/ellipse рисуват назъбено, затова формата се
# рисува в маска _SS пъти по-голяма, смалява се с box filter и се налага с d.bitmap.
# Координатите са непрекъснати: център на пиксел k е k+0.5.
_SS = 4


def _ss_box(ux: float, uy: float, q: float) -> list:
    """Bbox в _SS-маската за кръг с център (ux, uy) и радиус q (локални координати)."""
    return [(ux - q) * _SS, (uy - q) * _SS, (ux + q) * _SS - 1, (uy + q) * _SS - 1]


@lru_cache(maxsize=None)
def _track_mask(r: int, th: int) -> Image.Image:
    """Маска на целия пръстен (за track-а) с начало (cx-r-1, cy-r-1)."""
    n, c, ro = 2 * r + 3, r + 1.5, r + 0.5
    m = Image.new("L", (n * _SS, n * _SS), 0)
    md = ImageDraw.Draw(m)
    md.ellipse(_ss_box(c, c, ro), fill=255)
    md.ellipse(_ss_box(c, c, ro - th), fill=0)
    return m.reduce(_SS)


def _aa_ring(d, cx: int, cy: int, r: int, th: int, pct, track, color) -> None:
    """Track + дъга от 12 часа по часовниковата, със заоблени краища.

    Геометрията е като на PIL arc (външен ръб r, stroke th навътре), за да пасне на
    RING_GEOM и на маските в display.py. Без AA-ресни извън r+1.
    """
    x0, y0 = cx - r - 1, cy - r - 1
    d.bitmap((x0, y0), _track_mask(r, th), fill=track)
    if pct is None or pct <= 0:
        return
    sweep = min(100.0, pct) / 100.0 * 360.0
    n, c, ro = 2 * r + 3, r + 1.5, r + 0.5
    m = Image.new("L", (n * _SS, n * _SS), 0)
    md = ImageDraw.Draw(m)
    md.arc(_ss_box(c, c, ro), -90, -90 + sweep, fill=255, width=th * _SS)
    if sweep < 360:
        rm = ro - th / 2
        for a in (math.radians(-90), math.radians(-90 + sweep)):
            md.ellipse(_ss_box(c + rm * math.cos(a), c + rm * math.sin(a), th / 2), fill=255)
    d.bitmap((x0, y0), m.reduce(_SS), fill=color)


def _aa_disk(d, ux: float, uy: float, q: float, fill) -> None:
    """Плътен кръг с център (ux, uy) и радиус q в непрекъснати координати."""
    x0, y0 = math.floor(ux - q) - 1, math.floor(uy - q) - 1
    n = math.ceil(2 * q) + 3
    m = Image.new("L", (n * _SS, n * _SS), 0)
    ImageDraw.Draw(m).ellipse(_ss_box(ux - x0, uy - y0, q), fill=255)
    d.bitmap((x0, y0), m.reduce(_SS), fill=fill)


def draw_ring(d: ImageDraw.ImageDraw, cx: int, cy: int, r: int, th: int, pct, pct_size: int) -> None:
    """Радиален gauge: track + цветна дъга (от 12 часа, по часовниковата) + център %."""
    _aa_ring(d, cx, cy, r, th, pct, RING_TRACK, _ring_color(pct))
    s = f"{pct:.0f}%" if pct is not None else "--"
    d.text((cx, cy), s, font=_font(FONT_BOLD, pct_size), fill=TXT, anchor="mm")


def draw_calendar(d: ImageDraw.ImageDraw, x0: int, y0: int, w: int, h: int, now: datetime,
                  reset_date=None) -> None:
    """Месечен календар (Sunday-first). Червен pill върху деня на weekly reset."""
    cols = 7
    cw = w / cols
    reset_d = reset_date.astimezone().date() if reset_date else None
    # календарът показва МЕСЕЦА НА RESET-а (иначе при reset в следващ месец не се вижда)
    anchor = reset_d if reset_d else now.date()

    d.text((x0 + w / 2, y0), anchor.strftime("%B %Y").upper(), font=_font(FONT_BOLD, 13),
           fill=TXT, anchor="ma")
    hy = y0 + 22
    for i, ww in enumerate(["S", "M", "T", "W", "T", "F", "S"]):
        d.text((x0 + (i + 0.5) * cw, hy), ww, font=_font(FONT_REG, 11), fill=MUTED, anchor="ma")

    weeks = _calmod.Calendar(firstweekday=6).monthdayscalendar(anchor.year, anchor.month)
    gy = y0 + 40
    rh = min(18.0, (h - 40) / max(len(weeks), 1))

    for r, week in enumerate(weeks):
        for c, day in enumerate(week):
            if day == 0:
                continue
            cx = x0 + (c + 0.5) * cw
            cy = gy + (r + 0.5) * rh
            if reset_d is not None and day == reset_d.day:
                # solid червен pill: маркира конкретния weekly-reset ден. anchor.month
                # e reset_d.month, а `day != 0` иска ден от anchor месеца -> уникално
                pr = min(rh, cw) * 0.42
                d.ellipse([cx - pr, cy - pr, cx + pr, cy + pr], fill=DB_RED)
                d.text((cx, cy), str(day), font=_font(FONT_BOLD, 11),
                       fill=(255, 255, 255), anchor="mm")
            else:
                d.text((cx, cy), str(day), font=_font(FONT_REG, 11), fill=TXT, anchor="mm")


def _ctx_status_color(status) -> tuple:
    """'safe'→TEAL, 'warn'→AMBER, 'critical'→RED. None (без данни) → MUTED."""
    if status == "critical":
        return DB_RED
    if status == "warn":
        return DB_AMBER
    if status == "safe":
        return TEAL
    return MUTED


WIN_5H_MIN = 5 * 60.0
WIN_WK_MIN = 7 * 24 * 60.0


def _elapsed_min(window, window_total_min: float):
    """Минути от началото на прозореца до now. Clipнато в [1, total_min]."""
    if window is None or window.resets_at is None:
        return None
    rem_min = window.remaining().total_seconds() / 60.0
    return max(1.0, min(window_total_min, window_total_min - rem_min))


def _eta_min_to_pct(window, window_total_min: float, target: float):
    """Линейна прогноза: минути до target% на база текущия %/elapsed. None при безсмислен ETA.

    Формулата приема константен burn — груба, но полезна за „кога ще цъкне алармата".
    """
    if window is None:
        return None
    pct = window.utilization
    if pct >= target:
        return 0
    el = _elapsed_min(window, window_total_min)
    if el is None:
        return None
    burn_per_min = pct / el
    if burn_per_min <= 0:
        return None
    return int(round((target - pct) / burn_per_min))


def _fmt_eta_short(mins):
    if mins is None:
        return "—"
    if mins <= 0:
        return "now"
    if mins < 60:
        return f"{mins}m"
    return f"{mins // 60}h {mins % 60}m"


def _draw_big_header(d, w: int, hh: int, hdr_fill, alarm: bool, breaches,
                     models, profile, age, account=None) -> None:
    """Общ header за всички big modes (calm + focus). `age` — виж usage_age_label.
    Акаунтът е вдясно — същият ред като на SmallTV (account_line): винаги, с „!" /
    „?" по статуса на числата. Моделът се мести в средата, за да има място."""
    d.rectangle([0, 0, w, hh], fill=hdr_fill)
    cy = hh // 2
    if alarm:
        _warn_tri(d, 24, cy, 10)
        d.text((44, cy), "LIMIT  " + "  ".join(breaches),
               font=_font(FONT_BOLD, 18), fill=(255, 255, 255), anchor="lm")
        d.text((w - 14, cy), f"{age} old" if age else model_label(models),
               font=_font(FONT_BOLD, 15), fill=(255, 235, 235), anchor="rm")
        return
    d.line([12, hh, w - 12, hh], fill=DIVIDER, width=1)
    # заглавието не носи информация -> мястото му е за възрастта на данните (HDR_TITLE)
    _aa_disk(d, 19.5, cy + 0.5, 5, DB_AMBER if age else ACCENT)
    d.text((32, cy), f"DATA {age} OLD" if age else "CLAUDE USAGE", font=_font(FONT_BOLD, 16),
           fill=DB_AMBER if age else HEADER_TXT, anchor="lm")
    mf = _font(FONT_BOLD, 15)
    model = model_label(models)
    mx = w // 2 + 20
    d.text((mx, cy), model, font=mf, fill=ACCENT, anchor="mm")
    prefix, text, col = account_line(profile, account)
    f = _font(FONT_REG, 12)
    max_px = (w - 14) - (mx + mf.getlength(model) / 2 + 12)
    d.text((w - 14, cy), _fit_email(text, f, max_px, prefix), font=f, fill=col, anchor="rm")


def _draw_big_ring(d, cx: int, cy: int, r: int, th: int, pct, color,
                   center_text: str, center_size: int, center_color=None) -> None:
    """Голям gauge за focus mode: track + colored arc + свободно център-текст.

    Центърът НЕ е задължително „%" (CTX показва „227K"). Шрифт/цвят параметрични.
    """
    _aa_ring(d, cx, cy, r, th, pct, RING_TRACK, color)
    d.text((cx, cy), center_text, font=_font(FONT_BOLD, center_size),
           fill=center_color or TXT, anchor="mm")


_MINI_TEXT_INSET_PX = 5
_SMALL_MINI_TEXT_GAP = 1  # px между ъгъла на числото и вътрешния ръб на mini-то (SmallTV)


def _circle_fit_size(text: str, radius: float, max_size: int) -> int:
    """Най-големият bold размер, при който ink bbox-ът на текста (центриран) влиза в
    кръг с този радиус — ъглите, не само ширината. „52%" стига до ~18 px там, където
    fit по ширина с отстъп дава 14."""
    for s in range(max_size, 8, -1):
        x0, y0, x1, y1 = _font(FONT_BOLD, s).getbbox(text, anchor="mm")
        if max(math.hypot(x, y) for x in (x0, x1) for y in (y0, y1)) <= radius:
            return s
    return 9


def _draw_mini_gauge(d, cx: int, cy: int, r: int, th: int, pct, color,
                     center: str, label: str, sub: str, sub_fill,
                     circle_fit: bool = False) -> None:
    """Side-bar gauge за focus mode (small WK/CTX в 5H focus и т.н.).
    `circle_fit` — числото се вписва в кръга (SmallTV: там mini-то е r=26 и fit-ът по
    ширина го свиваше до 10–14 px). Turing остава на fit по ширина."""
    _aa_ring(d, cx, cy, r, th, pct, RING_TRACK, color)
    if circle_fit:
        size = _circle_fit_size(center, r - th - _SMALL_MINI_TEXT_GAP, 24)
    else:
        fit = 2 * (r - th - _MINI_TEXT_INSET_PX)
        size = next((s for s in range(20, 9, -1)
                     if _font(FONT_BOLD, s).getlength(center) <= fit), 9)
    d.text((cx, cy), center, font=_font(FONT_BOLD, size), fill=TXT, anchor="mm")
    d.text((cx, cy + r + 5), label, font=_font(FONT_BOLD, 12), fill=TXT, anchor="ma")
    if sub:
        d.text((cx, cy + r + 18), sub, font=_font(FONT_REG, 11), fill=sub_fill, anchor="ma")


def _cost(value, unpriced: bool, suffix: str = "", cents_below_10: bool = False):
    """(текст, цвят) на сума. Модел без цена: кехлибар като „DATA OLD" в header-а, а
    „≥" е долна граница — закръгляне нагоре би я надхвърлило, затова floor (след round:
    0.29 * 100 е 28.999…)."""
    if value is None:
        return "—", TXT
    digits = 2 if cents_below_10 and value < 10 else 0
    if unpriced:
        scale = 10 ** digits
        floored = math.floor(round(value * scale, 6)) / scale
        return f"≥${floored:.{digits}f}{suffix}", DB_AMBER
    return f"${value:.{digits}f}{suffix}", TXT


def _session_cost(snap):
    """(текст, цвят) на цената на показаната сесия по API цени (SES)."""
    cost = snap.session_cost if snap else None
    return _cost(cost.cost_usd if cost else None, bool(snap and snap.session_unpriced),
                 cents_below_10=True)


def _draw_cost_panel(d, x0: int, y0: int, x1: int, y1: int, snap) -> None:
    """Right-side cost card: burn / block → проекция / today / week. Общ за focus modes."""
    _card(d, [x0, y0, x1, y1])
    pad = 12

    block = snap.block if snap else None
    daily = snap.daily if snap else None
    burn = block.burn_cost_per_hour if block else None
    block_cost = block.cost_usd if block else None
    block_proj = block.projected_cost if block else None
    block_unpriced = bool(block and block.unpriced)
    today = daily.today_cost if daily else None
    week = daily.week_cost if daily else None

    y = y0 + 22
    d.text((x0 + pad, y), "BURN", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    burn_s, burn_col = _cost(burn, block_unpriced, "/h")
    d.text((x1 - pad, y), burn_s, font=_font(FONT_BOLD, 18), fill=burn_col, anchor="rm")
    y += 32

    d.text((x0 + pad, y), "BLOCK", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    block_s, block_col = _cost(block_cost, block_unpriced)
    d.text((x1 - pad, y), block_s, font=_font(FONT_BOLD, 16), fill=block_col, anchor="rm")
    y += 20
    if block_proj is not None:
        # Roboto Mono няма „→" (излиза празно) — „›" го има
        d.text((x0 + pad, y), "› proj", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
        proj_s, proj_col = _cost(block_proj, block_unpriced)
        # червено ако прогнозата надхвърли $200 (daily cap-а на Max x20 за месец)
        if block_proj > 200:
            proj_col = DB_RED
        d.text((x1 - pad, y), proj_s, font=_font(FONT_BOLD, 14), fill=proj_col, anchor="rm")
    y += 28

    d.line([x0 + pad, y, x1 - pad, y], fill=DIVIDER, width=1)
    y += 10

    d.text((x0 + pad, y), "today", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    today_s, today_col = _cost(today, bool(daily and daily.today_unpriced))
    d.text((x1 - pad, y), today_s, font=_font(FONT_BOLD, 14), fill=today_col, anchor="rm")
    y += 22
    d.text((x0 + pad, y), "week", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    week_s, week_col = _cost(week, bool(daily and daily.week_unpriced))
    d.text((x1 - pad, y), week_s, font=_font(FONT_BOLD, 14), fill=week_col, anchor="rm")


def _projected_pct(window, window_total_min: float):
    """Линейна прогноза на % в момента на reset. None — първите 8% от прозореца
    прогнозата е шум (5 мин на 5H стигат за „300%")."""
    if window is None:
        return None
    el = _elapsed_min(window, window_total_min)
    if el is None or el < 0.08 * window_total_min:
        return None
    return window.utilization * window_total_min / el


def _draw_pace_panel(d, x0: int, y0: int, x1: int, y1: int, fh, wk) -> None:
    """PACE: лентата е използваното, чертичката — изтеклото време от прозореца.
    Лента отвъд чертичката = по този темп 100% идва преди reset. Вдясно — прогнозата."""
    _card(d, [x0, y0, x1, y1])
    pad = 12
    d.text((x0 + pad, y0 + 16), "PACE", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    d.text((x1 - pad, y0 + 16), "at reset", font=_font(FONT_REG, 11), fill=MUTED, anchor="rm")
    bx0, bx1 = x0 + pad + 26, x1 - pad - 50
    track = Image.new("L", (bx1 - bx0 + 1, 9), 0)
    ImageDraw.Draw(track).rounded_rectangle([0, 0, bx1 - bx0, 8], radius=4, fill=255)
    y = y0 + 44
    for label, win, total in (("5H", fh, WIN_5H_MIN), ("WK", wk, WIN_WK_MIN)):
        d.text((x0 + pad, y), label, font=_font(FONT_BOLD, 12), fill=TXT, anchor="lm")
        d.bitmap((bx0, y - 4), track, fill=RING_TRACK)
        used = win.utilization if win else None
        fw = (bx1 - bx0) * min(100.0, used) / 100.0 if used else 0
        # Без минимална ширина (иначе ниското използване изглежда пред чертичката);
        # късата лента се реже по маската на track-а, за да не стърчи от заобления му край.
        if fw >= 1:
            bar = Image.new("L", track.size, 0)
            ImageDraw.Draw(bar).rounded_rectangle([0, 0, fw, 8], radius=min(4, int(fw // 2)),
                                                  fill=255)
            d.bitmap((bx0, y - 4), ImageChops.darker(track, bar), fill=_ring_color(used))
        el = _elapsed_min(win, total)
        if el is not None:
            tx = bx0 + (bx1 - bx0) * el / total
            d.line([tx, y - 8, tx, y + 8], fill=TXT, width=2)
        s, col = _pace_forecast(win, total)
        d.text((x1 - pad, y), s, font=_font(FONT_BOLD, 15), fill=col, anchor="rm")
        y += 32


def _pace_forecast(window, window_total_min: float):
    """(текст, цвят) на прогнозата за % при reset. Цветът е по риска да удариш лимита
    преди reset, не по праговете на използването: 76% при reset значи 24% резерв —
    това е teal, не amber."""
    proj = _projected_pct(window, window_total_min)
    if proj is None:
        return "—", MUTED
    if round(proj) >= 100:
        return "100%+", DB_RED
    return f"{proj:.0f}%", DB_AMBER if proj >= 90 else TEAL


def _eta_line(window, win_pct, window_total_min: float, big: bool):
    """(текст, цвят) на ETA реда до ALARM_PCT под голям 5H/WK пръстен — общ за big и
    small, за да не се разминат праговете. `win_pct` е реалният % (не показваният).
    Big и small се различават само по разредката на текста (small е по-тесен)."""
    if win_pct is not None and win_pct >= ALARM_PCT:
        return "ALARM ACTIVE", DB_RED
    eta = _eta_min_to_pct(window, window_total_min, ALARM_PCT)
    if eta is None:
        return ("ETA: —" if big else "ETA —"), MUTED
    gap = "  " if big else " "
    # ETA < 30 мин -> червено (ще гръмне скоро), < 2h -> кехлибар
    return (f"ETA {ALARM_PCT}%{gap}in {_fmt_eta_short(eta)}",
            DB_RED if eta < 30 else DB_AMBER if eta < 120 else MUTED)


def _ctx_hint(status):
    """(текст, цвят на текста, фон или None) на подсказката под голям CTX пръстен — общ
    за big и small. None, когато няма какво да се каже (safe / без сесия)."""
    if status == "critical":
        return "HANDOFF NOW", (255, 255, 255), DB_RED
    if status == "warn":
        return "consider /handoff", DB_AMBER, None
    return None


# --- Layout-ове (big = Turing 480x320) ---

# Геометрия на пръстените: mode -> ключ -> (cx, cy, r, th). Един източник за layout-а
# и за анимацията в display.py (dirty rects по пръстен). PIL рисува stroke-а НАВЪТРЕ
# от bbox-а: външен ръб r, вътрешен r-th+1.
_GEO_BIG = (145, 168, 88, 18)  # долният ръб y=256 — под него редовете reset/ETA (270, 288)
# Mini-тата пълнят дясната колона (x 302..470 с маската r+_MASK_PAD на display.py),
# под тях етикет + sub до y≈153, cost картата е от y=160.
_GEO_MINI_L = (343, 88, 36, 9)
_GEO_MINI_R = (427, 88, 36, 9)
RING_GEOM = {
    None: {"5h": (75, 110, 40, 10), "wk": (200, 110, 40, 10), "ctx": (140, 245, 52, 12)},
    "5h": {"5h": _GEO_BIG, "wk": _GEO_MINI_L, "ctx": _GEO_MINI_R},
    "wk": {"wk": _GEO_BIG, "5h": _GEO_MINI_L, "ctx": _GEO_MINI_R},
    "ctx": {"ctx": _GEO_BIG, "5h": _GEO_MINI_L, "wk": _GEO_MINI_R},
}


def ring_values(usage, session) -> dict:
    """Реалните стойности на пръстените: {"5h"|"wk": %, "ctx": tokens}; None = няма данни."""
    fh = usage.five_hour if usage else None
    wk = usage.seven_day if usage else None
    return {"5h": fh.utilization if fh else None,
            "wk": wk.utilization if wk else None,
            "ctx": session.tokens if session else None}


def _ctx_ring_look(tok, limit: int):
    """(pct, цвят, център) на CTX пръстен по tokens. None -> празен пръстен и „—"."""
    if tok is None:
        return None, MUTED, "—"
    col = _ctx_status_color(sc.status_for(tok, limit))
    return min(100.0, tok / limit * 100), col, f"{tok // 1000}K"


def session_label(session, maxlen: int) -> str:
    """'usage-monitoring +2' в maxlen знака: slug-ът се реже, „+N" (още активни) остава."""
    if not session:
        return "no session"
    more = f" +{session.others}" if session.others else ""
    slug, room = sc.display_slug(session.project_slug), max(2, maxlen - len(more))
    return (slug if len(slug) <= room else slug[:room - 1] + "…") + more


def _draw_minis(d, mode, ring, wins: dict, snap, limit: int) -> None:
    """Двата mini gauge-а на focus mode: 5H/WK в % + reset, CTX в K токени + цената на
    сесията (SES)."""
    for key, label in (("5h", "5H"), ("wk", "WK"), ("ctx", "CTX")):
        if key == mode:
            continue
        cx, cy, r, th = RING_GEOM[mode][key]
        sub_fill = MUTED
        if key == "ctx":
            pct, col, center = _ctx_ring_look(ring["ctx"], limit)
            sub = _session_cost(snap)[0]
            if snap and snap.session_unpriced:
                sub_fill = DB_AMBER
        else:
            pct, win = ring[key], wins[key]
            col, center = _ring_color(pct), f"{pct:.0f}%" if pct is not None else "--"
            sub = uc._fmt_delta(win.remaining()) if win else "—"
        _draw_mini_gauge(d, cx, cy, r, th, pct, col, center, label, sub, sub_fill)


def _draw_warn_tick(d, geom, limit: int) -> None:
    """Чертичка на CTX_WARN по CTX пръстена: 100% на дъгата е LIMIT, а hook-ът проговаря
    на WARN. Минава през лентата и стърчи 3px навън (в маската на display: r+_MASK_PAD)."""
    _draw_ring_tick(d, geom, sc.CTX_WARN / limit, TXT)


def _draw_ring_tick(d, geom, frac, color) -> None:
    """Радиална чертичка на дял `frac` от пръстена (0 = 12 часа, по часовниковата)."""
    if frac is None or not 0 < frac < 1:
        return
    cx, cy, r, th = geom
    ang = math.radians(-90 + frac * 360)
    dx, dy = math.cos(ang), math.sin(ang)
    ux, uy, r0, r1, half = cx + 0.5, cy + 0.5, r - 0.5 - th, r + 3.5, 1.0
    pts = [(ux + dx * rr + s * dy * half, uy + dy * rr - s * dx * half)
           for rr, s in ((r0, 1), (r1, 1), (r1, -1), (r0, -1))]
    x0 = math.floor(min(p[0] for p in pts)) - 1
    y0 = math.floor(min(p[1] for p in pts)) - 1
    n = math.ceil(max(max(p[0] for p in pts) - x0, max(p[1] for p in pts) - y0)) + 2
    m = Image.new("L", (n * _SS, n * _SS), 0)
    ImageDraw.Draw(m).polygon([((x - x0) * _SS, (y - y0) * _SS) for x, y in pts], fill=255)
    d.bitmap((x0, y0), m.reduce(_SS), fill=color)


def _draw_ctx_tip(d, geom, tok: int, limit: int, glow: float) -> None:
    """Светещ връх в края на CTX дъгата („горящ фитил"). glow 0..1: 0 = цветът на
    статуса, 1 = най-ярко (lerp към бяло) и най-голямо петно. Ползва се за pulse-а.
    """
    cx, cy, r, th = geom
    pct = min(100.0, tok / limit * 100)
    ang = math.radians(-90 + pct / 100 * 360)
    rr = r + 0.5 - th / 2  # средата на stroke-а (непрекъснати координати, като _aa_ring)
    tx, ty = cx + 0.5 + rr * math.cos(ang), cy + 0.5 + rr * math.sin(ang)
    rad = th * (0.45 + 0.2 * glow)
    base = _ctx_status_color(sc.status_for(tok, limit))
    col = tuple(min(255, round(c + (255 - c) * 0.55 * glow)) for c in base)
    _aa_disk(d, tx, ty, rad, col)


def _big_calm(d, w: int, h: int, usage, snap, session, fh, wk, ring) -> None:
    """Calm: малки 3 ring-а ляво (5H, WK, CTX) + cost и PACE карти дясно.

    Без календар — WK reset е и без това в subtext-а на WK ring-а.
    """
    geo = RING_GEOM[None]
    # 5H (top-left) и WK (top-right of left col)
    for key, label, win in (("5h", "5H", fh), ("wk", "WK", wk)):
        cx, cy, r, th = geo[key]
        draw_ring(d, cx, cy, r, th, ring[key], pct_size=20)
        d.text((cx, 160), label, font=_font(FONT_BOLD, 14), fill=TXT, anchor="ma")
        d.text((cx, 178), uc._fmt_delta(win.remaining()) if win else "—",
               font=_font(FONT_REG, 11), fill=MUTED, anchor="ma")

    # CTX ring (bottom, по-голям — гледа се най-често)
    cx, cy, r, th = geo["ctx"]
    ctx_pct, ctx_col, ctx_val = _ctx_ring_look(ring["ctx"], sc.ctx_limit(session))
    _draw_big_ring(d, cx, cy, r, th, ctx_pct, ctx_col, ctx_val, 24, ctx_col)
    d.text((cx, 305), session_label(session, 22), font=_font(FONT_BOLD, 11), fill=MUTED,
           anchor="ma")
    ses_s, ses_col = _session_cost(snap)
    d.text((248, 230), "SES", font=_font(FONT_REG, 11), fill=MUTED, anchor="ma")
    d.text((248, 246), ses_s, font=_font(FONT_BOLD, 16), fill=ses_col, anchor="ma")

    # Right side: cost горе, PACE в долния ъгъл
    _draw_cost_panel(d, 300, 54, w - 10, 206, snap)
    _draw_pace_panel(d, 300, 214, w - 10, h - 8, fh, wk)


def _big_focus_rate(d, w: int, h: int, mode: str, window, win_pct, ring,
                    label: str, window_total_min: float, snap, wins: dict,
                    limit: int) -> None:
    """Общ layout за focus_5h и focus_wk. `wins` = {"5h"|"wk": прозорец} за mini-тата.

    Голяма дъга ляво-център, ETA/reset отдолу, side bar с mini gauges + cost panel.
    `win_pct` е реалният % (ETA/аларма), `ring[mode]` — показваният в пръстена.
    """
    # Голям ring (ляво-център)
    shown = ring[mode]
    pct_s = f"{shown:.0f}%" if shown is not None else "—"
    cx, cy, r, th = RING_GEOM[mode][mode]
    _draw_big_ring(d, cx, cy, r, th, shown, _ring_color(shown), pct_s, 54)
    d.text((145, 55), label, font=_font(FONT_BOLD, 16), fill=MUTED, anchor="ma")

    # Info ред 1: reset at HH:MM / in Xh Ym
    y = 270
    if window and window.resets_at:
        reset_local = window.resets_at.astimezone()
        reset_s = reset_local.strftime("%H:%M")
        rem_s = uc._fmt_delta(window.remaining())
        d.text((145, y), f"reset {reset_s}  ·  in {rem_s}",
               font=_font(FONT_REG, 12), fill=MUTED, anchor="ma")
    else:
        d.text((145, y), "— no reset data —",
               font=_font(FONT_REG, 12), fill=MUTED, anchor="ma")

    # Info ред 2: ETA до ALARM_PCT (95% по default)
    y += 18
    eta_s, eta_col = _eta_line(window, win_pct, window_total_min, big=True)
    d.text((145, y), eta_s, font=_font(FONT_BOLD, 13), fill=eta_col, anchor="ma")

    # Right side: mini gauges + cost panel (cost long-term, gauges short)
    rx0 = 300
    rx1 = w - 10
    # 2 малки gauges горе
    _draw_minis(d, mode, ring, wins, snap, limit)
    # cost panel долу — отдолу под mini-те
    _draw_cost_panel(d, rx0, 160, rx1, h - 8, snap)


def _big_focus_5h(d, w: int, h: int, usage, snap, session, fh, wk, ring) -> None:
    """5H focus: голям 5h gauge + ETA + страничен WK/CTX + cost."""
    _big_focus_rate(d, w, h, "5h", fh, fh.utilization if fh else None, ring,
                    "5H", WIN_5H_MIN, snap, {"5h": fh, "wk": wk}, sc.ctx_limit(session))


def _big_focus_wk(d, w: int, h: int, usage, snap, session, fh, wk, ring) -> None:
    """WK focus: голям WK gauge + ETA (седмичен хоризонт) + страничен 5h/CTX + cost."""
    _big_focus_rate(d, w, h, "wk", wk, wk.utilization if wk else None, ring,
                    "WK", WIN_WK_MIN, snap, {"5h": fh, "wk": wk}, sc.ctx_limit(session))


def _big_focus_ctx(d, w: int, h: int, usage, snap, session, fh, wk, ring) -> None:
    """CTX focus: голям CTX gauge (token count в центъра) + compact hint + странична 5H/WK."""
    tok = session.tokens if session else 0
    limit = sc.ctx_limit(session)
    status = sc.status_for(tok, limit)

    # Голям CTX ring (показваната стойност — ring["ctx"]; hint-ът долу е по реалната)
    ctx_pct, ctx_col, ctx_val = _ctx_ring_look(ring["ctx"], limit)
    cx, cy, r, th = RING_GEOM["ctx"]["ctx"]
    # „1000K" при 48px е 146px мастило, а дупката на пръстена е 141px
    _draw_big_ring(d, cx, cy, r, th, ctx_pct, ctx_col, ctx_val,
                   48 if len(ctx_val) <= 4 else 40, ctx_col)
    d.text((145, 55), "CTX", font=_font(FONT_BOLD, 16), fill=MUTED, anchor="ma")

    ses_s, ses_col = _session_cost(snap)
    label_f, value_f = _font(FONT_REG, 12), _font(FONT_BOLD, 13)
    x = 145 - (label_f.getlength("SES ") + value_f.getlength(ses_s)) / 2
    d.text((x, 280), "SES ", font=label_f, fill=MUTED, anchor="ls")
    d.text((x + label_f.getlength("SES "), 280), ses_s, font=value_f, fill=ses_col, anchor="ls")

    # Slug + cap: под долния ръб на пръстена (y=256)
    d.text((145, 290), f"{session_label(session, 19)}  /{limit // 1000}K",
           font=_font(FONT_BOLD, 12), fill=MUTED, anchor="ma")

    # Action hint — долу, под slug-а
    hint = _ctx_hint(status)
    if hint:
        text, col, box = hint
        if box:
            # Bbox-ът му трябва да побере в dyn region (46..244) — иначе 6px ивици остават
            # при смяна critical→warn без mode-change (fresh-eyes F1).
            d.rounded_rectangle([52, 304, 238, h - 2], radius=6, fill=box)
        d.text((145, 311), text, font=_font(FONT_BOLD, 13 if box else 12), fill=col,
               anchor="mm")

    # Right side: mini 5H + WK + cost
    _draw_minis(d, "ctx", ring, {"5h": fh, "wk": wk}, snap, limit)
    _draw_cost_panel(d, 300, 160, w - 10, h - 8, snap)


# Dynamic regions по mode — display.py ги ползва за инкрементален redraw.
# Съдържа (x0, y0, x1, y1) региони, които се обновяват на всеки tick.
# При смяна на mode (pick_focus_mode върне различно) display.py форсира пълен redraw.
# Заглавието на header-а (точка + „CLAUDE USAGE" / „DATA 14m OLD") — до модела (x≥215).
HDR_TITLE = (8, 4, 214, 40)
BIG_DYN_REGIONS = {
    None: [  # calm: 3 ring-а ляво + cost и PACE карти дясно
        HDR_TITLE,
        (28, 54, 122, 196),    # 5H ring + label + reset
        (152, 54, 248, 196),   # WK ring + label + reset
        # CTX ring: AA ресните стигат до r+1 (y=192), върхът на pulse-а — още ~2px.
        # Slug-ът е до 22 знака по 7px (154px около x=140), опашките на буквите — до y=319.
        # По-тесен регион оставя части от стария slug при смяна на сесията.
        (60, 185, 220, 320),   # CTX ring + slug
        (210, 228, 286, 268),  # SES вдясно от CTX: до 7 знака по ~10px около x=248
        (302, 52, 470, 312),   # cost panel + PACE (чертичката на времето мърда всеки тик)
    ],
    "5h": [
        HDR_TITLE,
        (46, 60, 244, 316),    # голям ring + ETA + reset
        (302, 46, 470, 156),   # mini gauges WK/CTX (маската на пръстена + етикет/sub)
        (302, 160, 470, 312),  # cost panel
    ],
    "wk": [
        HDR_TITLE,
        (46, 60, 244, 316),
        (302, 46, 470, 156),
        (302, 160, 470, 312),
    ],
    "ctx": [
        HDR_TITLE,
        (46, 60, 244, 320),    # голям CTX ring + slug (y=290) + action hint (y=304..318)
        (302, 46, 470, 156),   # mini 5H/WK
        (302, 160, 470, 312),  # cost panel
    ],
}


# --- Small (SmallTV 240×240) — Turing layout-ът, свит ---
# Същите пръстени, тема (Midnight glow, auto по слънцето) и focus mode като Turing.
# Без суми — SmallTV не показва cost по дизайн и run.py не вика `ccusage session` за
# него — и без анимации (всеки кадър е JPEG във flash-а). PACE картата се свива до
# чертичка на изтеклото време по 5H/WK пръстена + прогнозата до reset countdown-а.
SMALL_HDR = 28
# Най-долният ред (baseline, anchor "ms") е акаунтът — чии са 5H/WK процентите. Буквите
# са 222..230, опашките до 232; алармената рамка почва от y=233.
SMALL_ACCOUNT_Y = 230
# Долният ръб на големия пръстен е y=178: под него reset (186), ETA (203) и HANDOFF
# кутията (200..218) — всичко над реда на акаунта.
_S_GEO_BIG = (84, 118, 60, 14)
# mini-тата: етикет + sub под горното свършват на y≈124, долното почва от y=136 и
# неговият sub свършва на y≈218. th=6 (не 8): повече място за числото вътре.
_S_GEO_MINI_T = (206, 72, 26, 6)
_S_GEO_MINI_B = (206, 162, 26, 6)
SMALL_RING_GEOM = {
    # calm: CTX долният ръб y=216 (WARN чертичката стърчи до 219, буквите на акаунта
    # почват от 222), етикетите CTX и /200K в ъглите на baseline 216
    None: {"5h": (60, 72, 36, 10), "wk": (180, 72, 36, 10), "ctx": (120, 178, 38, 11)},
    "5h": {"5h": _S_GEO_BIG, "wk": _S_GEO_MINI_T, "ctx": _S_GEO_MINI_B},
    "wk": {"wk": _S_GEO_BIG, "5h": _S_GEO_MINI_T, "ctx": _S_GEO_MINI_B},
    "ctx": {"ctx": _S_GEO_BIG, "5h": _S_GEO_MINI_T, "wk": _S_GEO_MINI_B},
}
_WIN_TOTAL = {"5h": WIN_5H_MIN, "wk": WIN_WK_MIN}
_LABEL = {"5h": "5H", "wk": "WK", "ctx": "CTX"}


def _pace_frac(window, window_total_min: float):
    """Изтеклият дял от прозореца (0..1) — чертичката на PACE. None без reset."""
    el = _elapsed_min(window, window_total_min)
    return None if el is None else el / window_total_min


def _text_parts(d, x: float, y: float, parts) -> None:
    """Ред от цветни парчета [(текст, font, цвят)], центриран по x (anchor top)."""
    x0 = x - sum(f.getlength(t) for t, f, _ in parts) / 2
    for t, f, col in parts:
        d.text((x0, y), t, font=f, fill=col, anchor="la")
        x0 += f.getlength(t)


def _fit_email(email: str, font, max_px: float, prefix: str = "") -> str:
    """prefix + email в max_px пиксела. Реже local-part-а („ivan.ta…@a1.bg"), домейнът
    остава — по него се познава чий е акаунтът (работен/личен), а при разминаване точно
    това трябва да се вижда. Само ако и „x…@домейн" не се събира, реже и домейна."""
    s = prefix + email
    if font.getlength(s) <= max_px:
        return s
    local, at, domain = email.rpartition("@")
    if at and local:
        tail = "…@" + domain
        for n in range(len(local) - 1, 0, -1):  # поне 1 знак от local-part-а
            s = prefix + local[:n] + tail
            if font.getlength(s) <= max_px:
                return s
    s = prefix + email
    while len(s) > 1 and font.getlength(s + "…") > max_px:
        s = s[:-1]
    return s + "…"


def account_line(profile, account):
    """(prefix, текст, цвят) на реда „чии са 5H/WK".

    `account` е статусът на числата ('match' / 'mismatch' / 'unknown', както
    `account.status` в usage_cache.json) или None, ако caller-ът не го подава.
    Разминаване -> червено „!" (и без profile — статусът идва от локални файлове, не
    от profile fetch-а). Без profile (fetch-ът пада, нови credentials) името на акаунта
    не се знае -> „? account". Незнаен статус -> кехлибарено „? account" БЕЗ email: при
    смяна на login / след рестарт email-ът е на новия акаунт, а числата може да са на
    стария, така че името би излъгало.
    """
    email = profile.email if profile else ""
    if account == "mismatch" or (profile and profile.mismatch_email):
        return "! ", email or "account", DB_RED
    if not email or account == "unknown":
        return "? ", "account", DB_AMBER
    return "", email, MUTED


def _small_account(d, w: int, profile, account) -> None:
    """Акаунтът — винаги, най-долу и центриран (Turing го има в header-а, lenti — долу
    вляво). При разминаване само цветът и „!" се сменят; slug-ът в header-а остава."""
    prefix, text, col = account_line(profile, account)
    f = _font(FONT_REG, 11)
    d.text((w // 2, SMALL_ACCOUNT_Y), _fit_email(text, f, w - 16, prefix), font=f, fill=col,
           anchor="ms")


def _small_header(d, w: int, alarm: bool, breaches, models, session, age) -> None:
    """Header: точка + slug на сесията (+N) ляво, модел дясно — или „DATA 14m OLD" в
    кехлибар, когато /usage е стар (като Turing). Акаунтът е на отделен ред най-долу
    (_small_account), така че slug-ът не изчезва при разминаване. Alarm -> червен LIMIT."""
    hh, cy = SMALL_HDR, SMALL_HDR // 2
    if alarm:
        d.rectangle([0, 0, w, hh], fill=DB_RED)
        _warn_tri(d, 13, cy, 7)
        d.text((26, cy), "LIMIT " + " ".join(breaches), font=_font(FONT_BOLD, 12),
               fill=(255, 255, 255), anchor="lm")
        return
    d.line([8, hh, w - 8, hh], fill=DIVIDER, width=1)
    right = f"DATA {age} OLD" if age else model_label(models)
    right_f = _font(FONT_BOLD, 11 if age else 12)
    d.text((w - 8, cy), right, font=right_f, fill=DB_AMBER if age else ACCENT, anchor="rm")
    _aa_disk(d, 11.5, cy + 0.5, 4, DB_AMBER if age else ACCENT)
    left_f = _font(FONT_BOLD, 12)
    room = int((w - 8 - right_f.getlength(right) - 10 - 20) // left_f.getlength("x"))
    d.text((20, cy), session_label(session, room), font=left_f, fill=HEADER_TXT, anchor="lm")


def _small_calm(d, fh, wk, ring, limit: int) -> None:
    """Calm: 5H + WK горе (reset › прогноза при reset), CTX по-голям долу."""
    geo = SMALL_RING_GEOM[None]
    for key, win in (("5h", fh), ("wk", wk)):
        cx, cy, r, th = geo[key]
        draw_ring(d, cx, cy, r, th, ring[key], pct_size=18)
        _draw_ring_tick(d, geo[key], _pace_frac(win, _WIN_TOTAL[key]), TXT)
        d.text((cx, cy + r + 5), _LABEL[key], font=_font(FONT_BOLD, 13), fill=TXT, anchor="ma")
        reg, bold = _font(FONT_REG, 11), _font(FONT_BOLD, 11)
        parts = [(uc._fmt_delta(win.remaining()) if win else "—", reg, MUTED)]
        fc_s, fc_col = _pace_forecast(win, _WIN_TOTAL[key])
        if fc_s != "—":
            # Roboto Mono няма „→" (излиза празно) — „›" го има
            parts += [(" › ", reg, MUTED), (fc_s, bold, fc_col)]
        _text_parts(d, cx, cy + r + 22, parts)

    cx, cy, r, th = geo["ctx"]
    pct, col, val = _ctx_ring_look(ring["ctx"], limit)
    _draw_big_ring(d, cx, cy, r, th, pct, col, val, 20 if len(val) <= 4 else 17, col)
    # над реда на акаунта (SMALL_ACCOUNT_Y); пръстенът на тази височина е само x 93..147
    d.text((10, 216), "CTX", font=_font(FONT_BOLD, 13), fill=MUTED, anchor="ls")
    d.text((230, 216), f"/{limit // 1000}K", font=_font(FONT_REG, 11), fill=MUTED,
           anchor="rs")


def _small_focus(d, mode: str, fh, wk, ring, session, limit: int) -> None:
    """Focus: голям пръстен ляво + 2 реда отдолу (като Turing) + 2 mini-та вдясно."""
    geom = SMALL_RING_GEOM[mode][mode]
    cx, cy, r, th = geom
    d.text((cx, SMALL_HDR + 6), _LABEL[mode], font=_font(FONT_BOLD, 13), fill=MUTED,
           anchor="ma")
    y1, y2 = cy + r + 8, cy + r + 25
    if mode == "ctx":
        pct, col, val = _ctx_ring_look(ring["ctx"], limit)
        _draw_big_ring(d, cx, cy, r, th, pct, col, val, 32 if len(val) <= 4 else 26, col)
        d.text((cx, y1), f"limit {limit // 1000}K", font=_font(FONT_REG, 11),
               fill=MUTED, anchor="ma")
        hint = _ctx_hint(sc.status_for(session.tokens, limit) if session else None)
        if hint:
            text, col, box = hint
            if box:
                d.rounded_rectangle([cx - 60, y2 - 3, cx + 60, y2 + 15], radius=5, fill=box)
                d.text((cx, y2 + 6), text, font=_font(FONT_BOLD, 12), fill=col, anchor="mm")
            else:
                d.text((cx, y2), text, font=_font(FONT_BOLD, 11), fill=col, anchor="ma")
    else:
        win, total, shown = (fh if mode == "5h" else wk), _WIN_TOTAL[mode], ring[mode]
        _draw_big_ring(d, cx, cy, r, th, shown, _ring_color(shown),
                       f"{shown:.0f}%" if shown is not None else "—", 32)
        _draw_ring_tick(d, geom, _pace_frac(win, total), TXT)
        if win and win.resets_at:
            reset_s = win.resets_at.astimezone().strftime("%H:%M")
            row1 = f"reset {reset_s} · in {uc._fmt_delta(win.remaining())}"
        else:
            row1 = "no reset data"
        d.text((cx, y1), row1, font=_font(FONT_REG, 11), fill=MUTED, anchor="ma")
        eta_s, eta_col = _eta_line(win, win.utilization if win else None, total, big=False)
        d.text((cx, y2), eta_s, font=_font(FONT_BOLD, 12), fill=eta_col, anchor="ma")

    # mini-тата: другите два пръстена (5H/WK в % + reset, CTX в K токени + лимита)
    wins = {"5h": fh, "wk": wk}
    for key in ("5h", "wk", "ctx"):
        if key == mode:
            continue
        g = SMALL_RING_GEOM[mode][key]
        if key == "ctx":
            pct, col, center = _ctx_ring_look(ring["ctx"], limit)
            sub = f"/{limit // 1000}K"
        else:
            pct, win = ring[key], wins[key]
            col, center = _ring_color(pct), f"{pct:.0f}%" if pct is not None else "--"
            sub = uc._fmt_delta(win.remaining()) if win else "—"
        # без PACE чертичка: на r=26 изглежда като драскотина, а не като мярка
        _draw_mini_gauge(d, *g, pct, col, center, _LABEL[key], sub, MUTED, circle_fit=True)


def render_dashboard(usage, snap, w: int, h: int,
                     profile=None, session=None, mode=None,
                     ring_override=None, ctx_tip=None, account=None) -> Image.Image:
    """Dashboard кадър — big (Turing 480x320) и small (SmallTV 240x240), всеки с 4
    layout-а: calm (mode=None) + focus 5h/wk/ctx. Small е big-ът, свит: без суми и PACE
    карта (PACE = чертичка по пръстена + прогноза), без анимации.

    `mode` се избира от pick_focus_mode(). Тук НЕ пресмятаме — приема mode-а, за да
    може display*.py да държи hysteresis state между tick-овете.

    `ring_override` ({"5h"|"wk": %, "ctx": tokens}) подменя показаната стойност на
    пръстена — дъга, цвят и число в центъра — за междинните кадри на анимацията.
    Всичко извън пръстена (ETA, аларма, hint-ове) остава по реалните данни.
    `ctx_tip` (0..1) рисува светещ връх в края на CTX дъгата — фаза на pulse-а. Само big.
    `account` ('match' / 'mismatch' / 'unknown' / None) — статусът на акаунта на числата
    (pc.numbers_status, смята го caller-ът: тук няма I/O). И двата размера: header-ът
    на big, редът най-долу на small — същият текст и цвят (account_line).
    """
    theme = theme_for_now()
    _apply_theme(theme)
    big = w >= 400
    img = _background(theme, w, h).copy()
    d = ImageDraw.Draw(img)

    fh = usage.five_hour if usage else None
    wk = usage.seven_day if usage else None
    models = snap.block.models if snap and snap.block else []

    breaches = alarm_breaches(usage)
    alarm = bool(breaches)
    ring = ring_values(usage, session)
    ring.update(ring_override or {})
    limit = sc.ctx_limit(session)

    if big:
        _draw_big_header(d, w, 44, DB_RED if alarm else NAVY, alarm, breaches, models,
                         profile, usage_age_label(usage), account)
        dispatch = {
            "5h": _big_focus_5h,
            "wk": _big_focus_wk,
            "ctx": _big_focus_ctx,
        }
        (dispatch.get(mode) or _big_calm)(d, w, h, usage, snap, session, fh, wk, ring)
        _draw_warn_tick(d, RING_GEOM[mode]["ctx"], limit)
        if ctx_tip is not None and ring["ctx"]:
            _draw_ctx_tip(d, RING_GEOM[mode]["ctx"], ring["ctx"], limit, ctx_tip)
    else:  # 240x240 (SmallTV)
        if not models and session and session.model:
            models = [session.model]  # ccusage мълчи -> моделът от сесията
        _small_header(d, w, alarm, breaches, models, session, usage_age_label(usage))
        if mode in ("5h", "wk", "ctx"):
            _small_focus(d, mode, fh, wk, ring, session, limit)
        else:
            _small_calm(d, fh, wk, ring, limit)
        _draw_warn_tick(d, SMALL_RING_GEOM[mode]["ctx"], limit)
        _small_account(d, w, profile, account)

    if alarm:  # червена рамка около целия екран
        bw = 6 if big else 5
        off = bw // 2
        d.rounded_rectangle([off, off, w - 1 - off, h - 1 - off], radius=10,
                            outline=DB_RED, width=bw)
    return img


# --- Чакащите сесии (само Turing): целият екран, докато поне една Claude сесия чака ---
# Първата (картата горе) е тази, към която води клавишът на devBook „следващата, която
# ме чака“ — редът е от waiting_client и тук не се пипа.
WAIT_KIND_LABEL = {"approval": "одобрение", "answer": "отговор", "action": "действие"}
WAIT_ROWS = 4          # редове под картата: виждат се 1 + WAIT_ROWS сесии
_WAIT_HDR = 44
_WAIT_CARD = (10, 52, 470, 138)
_WAIT_SOLO = (10, 52, 470, 310)
_WAIT_ROW_Y0 = 146
_WAIT_ROW_H = 40
# RobotoMono няма стрелки, отметки и emoji: без глиф знакът просто изчезва („a → b“ става
# „a  b“). Честите се заменят с ASCII, другите се махат заедно с двойния интервал.
_GLYPH_SWAPS = {"→": "->", "←": "<-", "⇒": "=>", "↔": "<->", "✓": "+", "✔": "+",
                "✗": "x", "✘": "x", "•": "·"}


@lru_cache(maxsize=4096)
def _has_glyph(path: str, ch: str) -> bool:
    """Има ли шрифтът знака: рисува го и го сравнява с .notdef (кодова точка без глиф)."""
    def bits(s):
        im = Image.new("L", (40, 40), 0)
        ImageDraw.Draw(im).text((4, 4), s, font=_font(path, 20), fill=255)
        return im.tobytes()
    return bits(ch) != bits("\U000E0001")


def renderable(text: str, path: str) -> str:
    """Текстът без знаците, които шрифтът няма (заменени или махнати), с единични интервали."""
    out = []
    for ch in text:
        if ch.isspace():
            out.append(" ")
        elif _has_glyph(path, ch):
            out.append(ch)
        else:
            out.append(_GLYPH_SWAPS.get(ch, ""))
    return " ".join("".join(out).split())


def _fit(text: str, font, max_px: float) -> str:
    """Текстът в max_px пиксела, отрязан с „…“ отзад."""
    if font.getlength(text) <= max_px:
        return text
    while text and font.getlength(text + "…") > max_px:
        text = text[:-1]
    return text.rstrip() + "…"


def _wrap(text: str, font, max_px: float, max_lines: int) -> list:
    """До max_lines реда по думи; каквото не се събира, се реже с „…“ на последния."""
    words, lines = text.split(), []
    while words and len(lines) < max_lines - 1:
        line = words.pop(0)
        while words and font.getlength(line + " " + words[0]) <= max_px:
            line += " " + words.pop(0)
        lines.append(_fit(line, font, max_px))  # дума, по-дълга от реда (път, URL)
    if words:
        lines.append(_fit(" ".join(words), font, max_px))
    return lines


def wait_split(n: int) -> tuple:
    """(колко се виждат, колко остават за „+N още“)."""
    shown = min(n, 1 + WAIT_ROWS)
    return shown, n - shown


def wait_age(since, now: datetime) -> str:
    """Откога чака: „<1 мин“, „7 мин“, „1ч 05м“, „2д 3ч“. Без време — „?“."""
    if since is None:
        return "?"
    mins = max(0, int((now - since).total_seconds() // 60))
    if mins < 1:
        return "<1 мин"
    if mins < 60:
        return f"{mins} мин"
    if mins < 24 * 60:
        return f"{mins // 60}ч {mins % 60:02d}м"
    return f"{mins // (24 * 60)}д {mins // 60 % 24}ч"


def _wait_color(kind) -> tuple:
    """Одобрението блокира работа -> кехлибар; отговор — акцент; действие — teal."""
    return {"approval": DB_AMBER, "answer": ACCENT, "action": TEAL}.get(kind, MUTED)


def _wait_label(kind) -> str:
    return WAIT_KIND_LABEL.get(kind, "чака")


def _wait_title(s) -> str:
    return renderable(s.title or "", FONT_REG)[:300] or "(без заглавие)"


def _wait_header(d, w: int, n: int, breaches) -> None:
    """Header-ът на екрана с чакащите. При аларма — червен, с пробитите прозорци вдясно
    (както на бюджета): 5H аларма не бива да се крие, докато сесия чака."""
    hh, cy = _WAIT_HDR, _WAIT_HDR // 2
    title = f"{n} СЕСИЯ ЧАКА" if n == 1 else f"{n} СЕСИИ ЧАКАТ"
    if breaches:
        d.rectangle([0, 0, w, hh], fill=DB_RED)
        _warn_tri(d, 24, cy, 10)
        d.text((44, cy), title, font=_font(FONT_BOLD, 17), fill=(255, 255, 255), anchor="lm")
        d.text((w - 14, cy), "LIMIT  " + "  ".join(breaches), font=_font(FONT_BOLD, 15),
               fill=(255, 235, 235), anchor="rm")
        return
    d.rectangle([0, 0, w, hh], fill=NAVY)
    d.line([12, hh, w - 12, hh], fill=DIVIDER, width=1)
    _aa_disk(d, 19.5, cy + 0.5, 5, DB_AMBER)
    d.text((32, cy), title, font=_font(FONT_BOLD, 16), fill=HEADER_TXT, anchor="lm")


def _kind_chip(d, x: int, y: int, kind, size: int, pad: int) -> int:
    """Етикетът на вида в цветно хапче; връща десния му ръб."""
    f = _font(FONT_BOLD, size)
    text = _wait_label(kind).upper()
    w, h = f.getlength(text) + 2 * pad, size + 10
    d.rounded_rectangle([x, y, x + w, y + h], radius=h // 2, fill=_wait_color(kind))
    d.text((x + w / 2, y + h / 2), text, font=f, fill=CARD, anchor="mm")
    return int(x + w)


def _wait_card(d, s, now: datetime, box, solo: bool) -> None:
    """Първата чакаща — тази, към която води клавишът: карта с рамка в цвета на вида."""
    x0, y0, x1, y1 = box
    col = _wait_color(s.kind)
    d.rounded_rectangle(box, radius=12, fill=CARD, outline=col, width=2)
    lx, rx = x0 + 16, x1 - 16
    if solo:
        _kind_chip(d, lx, y0 + 20, s.kind, 15, 12)
        d.text((rx, y0 + 33), wait_age(s.since, now), font=_font(FONT_BOLD, 22), fill=col,
               anchor="rm")
        pf = _font(FONT_BOLD, 30)
        d.text((lx, y0 + 82), _fit(renderable(s.project, FONT_BOLD), pf, rx - lx), font=pf,
               fill=TXT, anchor="lm")
        tf = _font(FONT_REG, 18)
        for i, line in enumerate(_wrap(_wait_title(s), tf, rx - lx, 5)):
            d.text((lx, y0 + 112 + 26 * i), line, font=tf, fill=TXT, anchor="la")
        return
    chip_right = _kind_chip(d, lx, y0 + 12, s.kind, 12, 10)
    age = wait_age(s.since, now)
    af = _font(FONT_BOLD, 16)
    d.text((rx, y0 + 23), age, font=af, fill=col, anchor="rm")
    pf = _font(FONT_BOLD, 20)
    max_px = rx - af.getlength(age) - 12 - (chip_right + 10)
    d.text((chip_right + 10, y0 + 23), _fit(renderable(s.project, FONT_BOLD), pf, max_px),
           font=pf, fill=TXT, anchor="lm")
    tf = _font(FONT_REG, 14)
    for i, line in enumerate(_wrap(_wait_title(s), tf, rx - lx, 2)):
        d.text((lx, y0 + 42 + 20 * i), line, font=tf, fill=TXT, anchor="la")


def _wait_row(d, s, now: datetime, y: int, last: bool, more: int = 0) -> None:
    """`more` — колко не се събират: „+N още“ отива на реда на последното заглавие (под
    него няма място до долния ръб и рамката на алармата)."""
    col = _wait_color(s.kind)
    lx, rx = 28, 462
    d.rounded_rectangle([14, y + 4, 18, y + 32], radius=2, fill=col)
    af = _font(FONT_BOLD, 13)
    age = wait_age(s.since, now)
    d.text((rx, y + 3), age, font=af, fill=col, anchor="ra")
    pf, kf = _font(FONT_BOLD, 15), _font(FONT_REG, 12)
    label = _wait_label(s.kind)
    room = rx - af.getlength(age) - 12 - lx - kf.getlength(label) - 10
    project = _fit(renderable(s.project, FONT_BOLD), pf, room)
    d.text((lx, y + 2), project, font=pf, fill=TXT, anchor="la")
    d.text((lx + pf.getlength(project) + 10, y + 5), label, font=kf, fill=col, anchor="la")
    tf = _font(FONT_REG, 12)
    title_rx = rx
    if more:
        mf = _font(FONT_BOLD, 12)
        tail = f"+{more} още"
        d.text((rx, y + 21), tail, font=mf, fill=TXT, anchor="ra")
        title_rx = rx - mf.getlength(tail) - 12
    d.text((lx, y + 21), _fit(_wait_title(s), tf, title_rx - lx), font=tf, fill=MUTED,
           anchor="la")
    if not last:
        d.line([lx, y + _WAIT_ROW_H - 2, rx, y + _WAIT_ROW_H - 2], fill=DIVIDER, width=1)


def render_waiting(waiting, w: int, h: int, now=None, usage=None) -> Image.Image:
    """Екранът с чакащите сесии (480x320). `waiting` — подреденият списък от
    waiting_client (project, kind, since, title). `usage` е само за алармата: червен
    header с пробитите прозорци + рамката, както на бюджета. Чист рендер: `now` идва
    отвън (default — сега), за да е тестваем."""
    now = now or datetime.now(timezone.utc)
    theme = theme_for_now()
    _apply_theme(theme)
    img = _background(theme, w, h).copy()
    d = ImageDraw.Draw(img)
    breaches = alarm_breaches(usage)
    _wait_header(d, w, len(waiting), breaches)
    shown, more = wait_split(len(waiting))
    if shown == 1:
        _wait_card(d, waiting[0], now, _WAIT_SOLO, solo=True)
    elif shown:
        _wait_card(d, waiting[0], now, _WAIT_CARD, solo=False)
        for i, s in enumerate(waiting[1:shown]):
            last = i == shown - 2
            _wait_row(d, s, now, _WAIT_ROW_Y0 + i * _WAIT_ROW_H, last, more if last else 0)
    if breaches:
        d.rounded_rectangle([3, 3, w - 4, h - 4], radius=10, outline=DB_RED, width=6)
    return img


def render_smalltv(usage, snap, bg=None, profile=None) -> Image.Image:
    """Старият SmallTV изглед 'rings': само 5H/WK пръстени + reset, плоски цветове на
    темата. `bg` се игнорира. Default-ът е lenti; dash е render_dashboard на 240x240."""
    theme = theme_for_now()
    _apply_theme(theme)
    w = h = 240
    img = Image.new("RGB", (w, h), DB_BG)
    d = ImageDraw.Draw(img)
    fh = usage.five_hour if usage else None
    wk = usage.seven_day if usage else None
    models = snap.block.models if snap and snap.block else []
    breaches = alarm_breaches(usage)
    alarm = bool(breaches)

    hh = 30
    d.rectangle([0, 0, w, hh], fill=DB_RED if alarm else NAVY)
    if alarm:
        _warn_tri(d, 13, hh // 2, 7)
        d.text((26, hh // 2), "LIMIT " + " ".join(breaches), font=_font(FONT_BOLD, 12),
               fill=(255, 255, 255), anchor="lm")
    else:
        if profile and profile.email:
            d.text((8, hh // 2), ("! " if profile.mismatch_email else "") + profile.email,
                   font=_font(FONT_REG, 11),
                   fill=L_RED if profile.mismatch_email else HEADER_TXT, anchor="lm")
        else:
            d.text((8, hh // 2), "CLAUDE", font=_font(FONT_BOLD, 14), fill=HEADER_TXT,
                   anchor="lm")
        d.text((w - 7, hh // 2), model_label(models), font=_font(FONT_BOLD, 12),
               fill=ACCENT, anchor="rm")

    for cx, label, win in ((62, "5H", fh), (178, "WK", wk)):
        draw_ring(d, cx, 110, 50, 13, win.utilization if win else None, 28)
        d.text((cx, 176), label, font=_font(FONT_BOLD, 16), fill=TXT, anchor="ma")
        d.text((cx, 198), uc._fmt_delta(win.remaining()) if win else "--",
               font=_font(FONT_REG, 13), fill=MUTED, anchor="ma")

    if alarm:
        d.rounded_rectangle([2, 2, w - 3, h - 3], radius=10, outline=DB_RED, width=5)
    return img


# --- SmallTV "ЛЕНТИ" палитра (ФИКСИРАНА terminal dark — независима от темата) ---
# Виж Claude Usage Physical Dashboard/handoff/smalltv-lenti-spec.md
L_BG = (11, 14, 20)
L_BORDER = (35, 42, 56)       # divider / track рамка
L_TXT = (226, 231, 240)
L_MUTED = (142, 152, 172)
L_DIM = (92, 102, 120)        # footer label-и
L_TEAL = (38, 178, 170)
L_AMBER = (245, 175, 55)
L_RED = (228, 82, 82)
L_TRACK = (14, 18, 25)        # фон на bar-а
L_REDBG = (42, 18, 24)        # crit track / strip fill
L_REDBORDER = (58, 36, 48)    # crit track рамка


def _l_rate_color(pct) -> tuple:
    """5H / WK: <70 teal, 70-90 amber, ≥90 red. None → muted."""
    if pct is None:
        return L_MUTED
    if pct >= 90:
        return L_RED
    if pct >= 70:
        return L_AMBER
    return L_TEAL


def _l_ctx_color(status) -> tuple:
    return {"critical": L_RED, "warn": L_AMBER, "safe": L_TEAL}.get(status, L_MUTED)


def _lenti_bar(d, x, y, w, h, frac, color, red=False, cells=15, seg=4, gap=2,
               mark=None) -> None:
    """Segmented "лента": рамка + track фон + плътни сегменти до frac.

    Празната част е само тъмен track (без outline-нати клетки, за разлика от
    draw_segmented). Клетките се събират в (w-4)px съдържание: за w=92, cells=15
    (15·4 + 14·2 = 88 = 92-4). При смяна на ширината подай подходящ cells.
    `mark` (0..1) — чертички над и под лентата в процепа преди клетката на mark.
    """
    border = L_REDBORDER if red else L_BORDER
    track = L_REDBG if red else L_TRACK
    d.rounded_rectangle([x, y, x + w - 1, y + h - 1], radius=2, outline=border, fill=track, width=1)
    ix, iy, ih = x + 2, y + 2, h - 4  # 1px рамка + 1px padding
    filled = int(round(max(0.0, min(1.0, frac)) * cells))
    for i in range(filled):
        cx0 = ix + i * (seg + gap)
        d.rectangle([cx0, iy, cx0 + seg - 1, iy + ih - 1], fill=color)
    if mark is not None:
        mx = ix + round(mark * cells) * (seg + gap) - gap // 2
        d.line([mx, y - 4, mx, y - 1], fill=L_MUTED, width=1)
        d.line([mx, y + h, mx, y + h + 3], fill=L_MUTED, width=1)


def render_smalltv_lenti(usage, snap, session=None, profile=None) -> Image.Image:
    """SmallTV 240×240 "ЛЕНТИ" изглед (Claude Design handoff).

    Terminal естетика: header `>_ slug` + модел, 3 segmented ленти (5H/WK/CTX),
    footer TODAY/BURN/RESET. Critical strip при CTX≥100K, alarm рамка+banner при
    rate-limit ≥95%. Фиксирана dark палитра (не се влияе от theme_for_now).
    Спец: Claude Usage Physical Dashboard/handoff/smalltv-lenti-spec.md
    """
    W = H = 240
    img = Image.new("RGB", (W, H), L_BG)
    d = ImageDraw.Draw(img)

    def fb(size):
        return _font(FONT_BOLD, size)

    def fr(size):
        return _font(FONT_REG, size)

    fh = usage.five_hour if usage else None
    wk = usage.seven_day if usage else None
    fhp = fh.utilization if fh else None
    wkp = wk.utilization if wk else None
    tok = session.tokens if session else None
    limit = sc.ctx_limit(session)
    ctx_status = sc.status_for(tok, limit) if tok is not None else None
    models = snap.block.models if snap and snap.block else []

    breaches = alarm_breaches(usage)      # 5H/WK ≥ ALARM_PCT
    alarm = bool(breaches)
    critical = (tok is not None and tok >= limit) and not alarm  # alarm печели

    # --- header (пада под banner-а при alarm) ---
    if alarm:
        d.rectangle([15, 8, 225, 30], fill=L_RED)
        d.rectangle([21, 15, 28, 22], fill=L_BG)  # квадратчето е рисувано: „■" липсва в шрифта
        d.text((34, 19), "LIMIT ALARM", font=fb(13), fill=L_BG, anchor="lm")
        names = [n for n, p in (("5H", fhp), ("WK", wkp))
                 if p is not None and p >= ALARM_PCT]
        d.text((219, 19), f"{'·'.join(names)} ≥ {ALARM_PCT}%",
               font=fb(10), fill=L_BG, anchor="rm")
        hy, dy, rows_y = 46, 56, (82, 142, 202)
    else:  # critical вече няма strip → същото разстояние като normal
        hy, dy, rows_y = 17, 28, (66, 134, 202)

    age = usage_age_label(usage)
    right = f"DATA {age} OLD" if age else model_label(models).upper()
    room = int((230 - fb(10).getlength(right) - 8 - 10) // fb(12).getlength("x")) - 3  # „>_ "
    d.text((10, hy), ">_ " + session_label(session, room), font=fb(12), fill=L_TXT, anchor="lm")
    d.text((230, hy), right, font=fb(10), fill=L_AMBER, anchor="rm")
    d.line([10, dy, 230, dy], fill=L_BORDER, width=1)

    # --- 3 gauge ленти: label + лента + голямо число + под него countdown/лимит ---
    # 5H/WK subtext = колко остава до reset на брояча; CTX = лимит (или RESTART при crit).
    ctx_col = _l_ctx_color(ctx_status)
    ctx_frac = min(1.0, tok / max(limit, 1)) if tok is not None else 0.0
    ctx_warn = sc.CTX_WARN / limit if sc.CTX_WARN < limit else None
    ctx_val = f"{tok // 1000}K" if tok is not None else "--"
    if critical:
        ctx_sub = "RESTART"
    elif tok is not None:
        ctx_sub = f"/{limit // 1000}K"
    else:
        ctx_sub = ""
    c5, cwk = _l_rate_color(fhp), _l_rate_color(wkp)
    # Ред: CTX най-горе (гледа се най-често — пълни се за минути), после 5H и WK.
    specs = [
        ("CTX", ctx_frac, ctx_col, ctx_val, ctx_sub, critical),
        ("5H", (fhp or 0) / 100.0, c5, f"{fhp:.0f}%" if fhp is not None else "--",
         uc._fmt_delta(fh.remaining()) if fh else "--", c5 == L_RED),
        ("WK", (wkp or 0) / 100.0, cwk, f"{wkp:.0f}%" if wkp is not None else "--",
         uc._fmt_delta(wk.remaining()) if wk else "--", cwk == L_RED),
    ]
    for (label, frac, color, val, sub, sub_red), y in zip(specs, rows_y):
        d.text((10, y - 6), label, font=fb(16), fill=L_MUTED, anchor="lm")
        _lenti_bar(d, 44, y - 16, 92, 16, frac, color, red=(color == L_RED),
                   mark=ctx_warn if label == "CTX" else None)
        vcol = L_TXT if color == L_TEAL else color
        d.text((232, y - 4), val, font=fb(30), fill=vcol, anchor="rm")
        if sub:
            d.text((232, y + 22), sub, font=fb(13),
                   fill=L_RED if sub_red else L_MUTED, anchor="rm")

    # --- акаунт (долу-ляво, под WK лентата): чии са 5H/WK процентите ---
    # Червено + "!" когато token-ът е на друг акаунт от активния в Claude Code.
    if profile and profile.email:
        bad = bool(profile.mismatch_email)
        # 13px bold ≈ 8px/знак -> до ~21 знака, без да застъпи WK countdown-а вдясно
        d.text((10, 226), (("! " if bad else "") + profile.email)[:21], font=fb(13),
               fill=L_RED if bad else L_MUTED, anchor="lm")

    # --- alarm рамка (5px, накрая — над всичко) ---
    if alarm:
        d.rectangle([0, 0, W - 1, H - 1], outline=L_RED, width=5)
    return img
