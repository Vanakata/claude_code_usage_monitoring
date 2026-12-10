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
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont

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
    """['claude-opus-4-8'] -> 'Opus 4.8'. При няколко — най-силния (opus>sonnet>haiku)."""
    if not models:
        return "--"
    rank = {"opus": 0, "sonnet": 1, "haiku": 2}
    top = min(models, key=lambda m: next((v for k, v in rank.items() if k in m), 9))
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


# --- Dashboard тема (DARK, радиални пръстени) ---
DB_BG = (16, 20, 30)          # тъмен фон
CARD = (28, 34, 50)           # тъмна карта
NAVY = (22, 28, 46)           # header лента (тъмно navy)
TXT = (226, 231, 240)         # основен светъл текст
HEADER_TXT = (236, 240, 248)
DB_AMBER = (245, 175, 55)     # accent (модел)
TEAL = (38, 178, 170)         # ring нисък %
MUTED = (142, 152, 172)       # вторичен текст
RING_TRACK = (45, 53, 72)     # празна част на пръстена
DB_RED = (228, 82, 82)


def _apply_theme(mode: str) -> None:
    """Сетва цветовете на палитрата (light / dark)."""
    global DB_BG, CARD, NAVY, TXT, HEADER_TXT, DB_AMBER, TEAL, MUTED, RING_TRACK, DB_RED
    if mode == "light":
        DB_BG, CARD, NAVY, TXT = (236, 239, 243), (255, 255, 255), (28, 42, 74), (28, 42, 74)
        HEADER_TXT, DB_AMBER, TEAL = (244, 247, 250), (245, 166, 35), (26, 150, 150)
        MUTED, RING_TRACK, DB_RED = (122, 134, 152), (220, 225, 232), (220, 70, 70)
    else:  # dark
        DB_BG, CARD, NAVY, TXT = (16, 20, 30), (28, 34, 50), (22, 28, 46), (226, 231, 240)
        HEADER_TXT, DB_AMBER, TEAL = (236, 240, 248), (245, 175, 55), (38, 178, 170)
        MUTED, RING_TRACK, DB_RED = (142, 152, 172), (45, 53, 72), (228, 82, 82)


def theme_for_now() -> str:
    """Активна тема: env CLAUDE_USAGE_THEME=light|dark|auto (default auto по час).

    Auto: светло между DAY_START и DAY_END (default 07–19), иначе тъмно.
    """
    mode = os.environ.get("CLAUDE_USAGE_THEME", "auto").lower()
    if mode in ("light", "dark"):
        return mode
    start = int(os.environ.get("CLAUDE_USAGE_DAY_START", "7"))
    end = int(os.environ.get("CLAUDE_USAGE_DAY_END", "19"))
    return "light" if start <= datetime.now().hour < end else "dark"


ALARM_PCT = int(os.environ.get("CLAUDE_USAGE_ALARM_PCT", "95"))  # праг за аларма

# --- Focus mode thresholds (hysteresis — enter > exit за да не мига при осцилация) ---
# Когато метрика прекоси ENTER, Turing сменя на focus layout за тая метрика.
# Остава там докато не падне под EXIT. Приоритет: 5H > CTX > WK (5H е най-критичен
# → ratelimit = работа спира; CTX е бавен → recoverable с /compact; WK е дълъг хоризонт).
FOCUS_5H_ENTER = int(os.environ.get("CLAUDE_USAGE_FOCUS_5H_ENTER", "85"))
FOCUS_5H_EXIT = int(os.environ.get("CLAUDE_USAGE_FOCUS_5H_EXIT", "80"))
FOCUS_WK_ENTER = int(os.environ.get("CLAUDE_USAGE_FOCUS_WK_ENTER", "85"))
FOCUS_WK_EXIT = int(os.environ.get("CLAUDE_USAGE_FOCUS_WK_EXIT", "80"))
# Focus ENTER/EXIT дериват от sc.CTX_WARN (което идва от hook-калибрацията).
# Default: ENTER е 50K под WARN (вижда се още преди hook-ът да проговори),
# EXIT е още 50K по-ниско за hysteresis buffer. Env override-ват директно.
FOCUS_CTX_ENTER = int(os.environ.get("CLAUDE_USAGE_FOCUS_CTX_ENTER", "0")) \
                  or max(50_000, sc.CTX_WARN - 50_000)
FOCUS_CTX_EXIT = int(os.environ.get("CLAUDE_USAGE_FOCUS_CTX_EXIT", "0")) \
                 or max(30_000, sc.CTX_WARN - 100_000)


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
    if _hits(ctx, FOCUS_CTX_ENTER, FOCUS_CTX_EXIT, prev_mode == "ctx"):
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


def draw_ring(d: ImageDraw.ImageDraw, cx: int, cy: int, r: int, th: int, pct, pct_size: int) -> None:
    """Радиален gauge: сив track + цветна дъга (от 12 часа, по часовниковата) + център %."""
    box = [cx - r, cy - r, cx + r, cy + r]
    d.arc(box, 0, 360, fill=RING_TRACK, width=th)
    if pct is not None and pct > 0:
        d.arc(box, -90, -90 + min(100.0, pct) / 100.0 * 360.0, fill=_ring_color(pct), width=th)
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
                     models, profile) -> None:
    """Общ header за всички big modes (calm + focus)."""
    d.rectangle([0, 0, w, hh], fill=hdr_fill)
    if alarm:
        _warn_tri(d, 24, hh // 2, 10)
        d.text((44, hh // 2), "LIMIT  " + "  ".join(breaches),
               font=_font(FONT_BOLD, 18), fill=(255, 255, 255), anchor="lm")
        d.text((w - 14, hh // 2), model_label(models),
               font=_font(FONT_BOLD, 15), fill=(255, 235, 235), anchor="rm")
        return
    d.text((16, hh // 2), "CLAUDE USAGE",
           font=_font(FONT_BOLD, 20), fill=HEADER_TXT, anchor="lm")
    if profile and profile.email:
        d.text((w // 2, hh // 2), model_label(models),
               font=_font(FONT_BOLD, 16), fill=DB_AMBER, anchor="mm")
        d.text((w - 14, hh // 2),
               ("! " if profile.mismatch_email else "") + profile.email,
               font=_font(FONT_REG, 13),
               fill=L_RED if profile.mismatch_email else HEADER_TXT, anchor="rm")
    else:
        d.text((w - 14, hh // 2), model_label(models),
               font=_font(FONT_BOLD, 16), fill=DB_AMBER, anchor="rm")


def _draw_big_ring(d, cx: int, cy: int, r: int, th: int, pct, color,
                   center_text: str, center_size: int, center_color=None) -> None:
    """Голям gauge за focus mode: track + colored arc + свободно център-текст.

    Центърът НЕ е задължително „%" (CTX показва „227K"). Шрифт/цвят параметрични.
    """
    box = [cx - r, cy - r, cx + r, cy + r]
    d.arc(box, 0, 360, fill=RING_TRACK, width=th)
    if pct is not None and pct > 0:
        d.arc(box, -90, -90 + min(100.0, pct) / 100.0 * 360.0,
              fill=color, width=th)
    d.text((cx, cy), center_text, font=_font(FONT_BOLD, center_size),
           fill=center_color or TXT, anchor="mm")


def _draw_mini_gauge(d, cx: int, cy: int, r: int, th: int, pct,
                     label: str, sub: str) -> None:
    """Side-bar gauge за focus mode (small WK/CTX в 5H focus и т.н.)."""
    draw_ring(d, cx, cy, r, th, pct, pct_size=14)
    d.text((cx, cy + r + 8), label, font=_font(FONT_BOLD, 11), fill=TXT, anchor="ma")
    if sub:
        d.text((cx, cy + r + 22), sub, font=_font(FONT_REG, 10), fill=MUTED, anchor="ma")


def _draw_cost_panel(d, x0: int, y0: int, x1: int, y1: int, snap) -> None:
    """Right-side cost card: burn / block → проекция / today / week. Общ за focus modes."""
    d.rounded_rectangle([x0, y0, x1, y1], radius=10, fill=CARD)
    pad = 10

    block = snap.block if snap else None
    daily = snap.daily if snap else None
    burn = block.burn_cost_per_hour if block else None
    block_cost = block.cost_usd if block else None
    block_proj = block.projected_cost if block else None
    today = daily.today_cost if daily else None
    week = daily.week_cost if daily else None

    y = y0 + 22
    d.text((x0 + pad, y), "BURN", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    burn_s = f"${burn:.0f}/h" if burn is not None else "—"
    d.text((x1 - pad, y), burn_s, font=_font(FONT_BOLD, 18), fill=TXT, anchor="rm")
    y += 32

    d.text((x0 + pad, y), "BLOCK", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    block_s = f"${block_cost:.0f}" if block_cost is not None else "—"
    d.text((x1 - pad, y), block_s, font=_font(FONT_BOLD, 16), fill=TXT, anchor="rm")
    y += 20
    if block_proj is not None:
        d.text((x0 + pad, y), "→ proj", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
        # червено ако прогнозата надхвърли $200 (daily cap-а на Max x20 за месец)
        proj_col = DB_RED if block_proj > 200 else TXT
        d.text((x1 - pad, y), f"${block_proj:.0f}",
               font=_font(FONT_BOLD, 14), fill=proj_col, anchor="rm")
    y += 28

    d.line([x0 + pad, y, x1 - pad, y], fill=RING_TRACK, width=1)
    y += 10

    d.text((x0 + pad, y), "today", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    d.text((x1 - pad, y), f"${today:.0f}" if today is not None else "—",
           font=_font(FONT_BOLD, 14), fill=TXT, anchor="rm")
    y += 22
    d.text((x0 + pad, y), "week", font=_font(FONT_REG, 11), fill=MUTED, anchor="lm")
    d.text((x1 - pad, y), f"${week:.0f}" if week is not None else "—",
           font=_font(FONT_BOLD, 14), fill=TXT, anchor="rm")


# --- Layout-ове (big = Turing 480x320) ---

# Геометрия на пръстените: mode -> ключ -> (cx, cy, r, th). Един източник за layout-а
# и за анимацията в display.py (dirty rects по пръстен). PIL рисува stroke-а НАВЪТРЕ
# от bbox-а: външен ръб r, вътрешен r-th+1.
_GEO_BIG = (145, 180, 95, 20)
_GEO_MINI_L = (345, 90, 24, 7)
_GEO_MINI_R = (425, 90, 24, 7)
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


def _ctx_ring_look(tok):
    """(pct, цвят, център) на CTX пръстен по tokens. None -> празен пръстен и „—"."""
    if tok is None:
        return None, MUTED, "—"
    col = _ctx_status_color(sc.status_for(tok))
    return min(100.0, tok / sc.CTX_LIMIT * 100), col, f"{tok // 1000}K"


def _ctx_mini_pct(tok):
    return (tok / sc.CTX_LIMIT) * 100 if tok is not None else None


def _draw_ctx_tip(d, geom, tok: int, glow: float) -> None:
    """Светещ връх в края на CTX дъгата („горящ фитил"). glow 0..1: 0 = цветът на
    статуса, 1 = най-ярко (lerp към бяло) и най-голямо петно. Ползва се за pulse-а.
    """
    cx, cy, r, th = geom
    pct = min(100.0, tok / sc.CTX_LIMIT * 100)
    ang = math.radians(-90 + pct / 100 * 360)
    rr = r - th / 2  # средата на stroke-а
    tx, ty = cx + rr * math.cos(ang), cy + rr * math.sin(ang)
    rad = th * (0.45 + 0.2 * glow)
    base = _ctx_status_color(sc.status_for(tok))
    col = tuple(min(255, round(c + (255 - c) * 0.55 * glow)) for c in base)
    d.ellipse([tx - rad, ty - rad, tx + rad, ty + rad], fill=col)


def _big_calm(d, w: int, h: int, usage, snap, session, fh, wk, ring) -> None:
    """Calm: малки 3 ring-а ляво (5H, WK, CTX) + cost panel дясно.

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
    ctx_pct, ctx_col, ctx_val = _ctx_ring_look(ring["ctx"])
    _draw_big_ring(d, cx, cy, r, th, ctx_pct, ctx_col, ctx_val, 24, ctx_col)
    slug = sc.display_slug(session.project_slug) if session else "no session"
    d.text((cx, 305), slug[:22], font=_font(FONT_BOLD, 11), fill=MUTED, anchor="ma")

    # Right side: cost panel
    _draw_cost_panel(d, 300, 52, w - 10, h - 8, snap)


def _big_focus_rate(d, w: int, h: int, mode: str, window, win_pct, ring,
                    label: str, window_total_min: float, snap, mini_rings) -> None:
    """Общ layout за focus_5h и focus_wk. `mini_rings` = списък (ключ,pct,label,sub).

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
    eta = _eta_min_to_pct(window, window_total_min, ALARM_PCT)
    y += 18
    if win_pct is not None and win_pct >= ALARM_PCT:
        eta_s = "ALARM ACTIVE"
        eta_col = DB_RED
    elif eta is None:
        eta_s = "ETA: —"
        eta_col = MUTED
    else:
        eta_s = f"ETA {ALARM_PCT}%  in {_fmt_eta_short(eta)}"
        # ETA < 30 мин → червен цвят (ще гръмне скоро)
        eta_col = DB_RED if eta < 30 else DB_AMBER if eta < 120 else MUTED
    d.text((145, y), eta_s, font=_font(FONT_BOLD, 13), fill=eta_col, anchor="ma")

    # Right side: mini gauges + cost panel (cost long-term, gauges short)
    rx0 = 300
    rx1 = w - 10
    # 2 малки gauges горе
    for key, pct, lab, sub in mini_rings:
        cx, cy, r, th = RING_GEOM[mode][key]
        _draw_mini_gauge(d, cx, cy, r, th, pct, lab, sub)
    # cost panel долу — отдолу под mini-те
    _draw_cost_panel(d, rx0, 160, rx1, h - 8, snap)


def _big_focus_5h(d, w: int, h: int, usage, snap, session, fh, wk, ring) -> None:
    """5H focus: голям 5h gauge + ETA + страничен WK/CTX + cost."""
    tok = session.tokens if session else None
    ctx_sub = f"{tok // 1000}K" if tok is not None else "—"
    mini = [
        ("wk", ring["wk"], "WK", uc._fmt_delta(wk.remaining()) if wk else "—"),
        ("ctx", _ctx_mini_pct(ring["ctx"]), "CTX", ctx_sub),
    ]
    _big_focus_rate(d, w, h, "5h", fh, fh.utilization if fh else None, ring,
                    "5H", 300.0, snap, mini)


def _big_focus_wk(d, w: int, h: int, usage, snap, session, fh, wk, ring) -> None:
    """WK focus: голям WK gauge + ETA (седмичен хоризонт) + страничен 5h/CTX + cost."""
    tok = session.tokens if session else None
    ctx_sub = f"{tok // 1000}K" if tok is not None else "—"
    mini = [
        ("5h", ring["5h"], "5H", uc._fmt_delta(fh.remaining()) if fh else "—"),
        ("ctx", _ctx_mini_pct(ring["ctx"]), "CTX", ctx_sub),
    ]
    _big_focus_rate(d, w, h, "wk", wk, wk.utilization if wk else None, ring,
                    "WK", 7 * 24 * 60.0, snap, mini)


def _big_focus_ctx(d, w: int, h: int, usage, snap, session, fh, wk, ring) -> None:
    """CTX focus: голям CTX gauge (token count в центъра) + compact hint + странична 5H/WK."""
    tok = session.tokens if session else 0
    status = sc.status_for(tok)

    # Голям CTX ring (показваната стойност — ring["ctx"]; hint-ът долу е по реалната)
    ctx_pct, ctx_col, ctx_val = _ctx_ring_look(ring["ctx"])
    cx, cy, r, th = RING_GEOM["ctx"]["ctx"]
    _draw_big_ring(d, cx, cy, r, th, ctx_pct, ctx_col, ctx_val, 48, ctx_col)
    d.text((145, 55), "CTX", font=_font(FONT_BOLD, 16), fill=MUTED, anchor="ma")

    # Slug + cap: разделен от долната част на пръстена (stroke extends to y≈285)
    slug = sc.display_slug(session.project_slug) if session else "no session"
    d.text((145, 290), f"{slug[:18]}  /{sc.CTX_LIMIT // 1000}K",
           font=_font(FONT_BOLD, 12), fill=MUTED, anchor="ma")

    # Action hint — долу, под slug-а
    if status == "critical":
        # Bbox-ът му трябва да побере в dyn region (46..244) — иначе 6px ивици остават
        # при смяна critical→warn без mode-change (fresh-eyes F1).
        d.rounded_rectangle([52, 304, 238, h - 2], radius=6, fill=DB_RED)
        d.text((145, 311), "HANDOFF NOW",
               font=_font(FONT_BOLD, 13), fill=(255, 255, 255), anchor="mm")
    elif status == "warn":
        d.text((145, 311), "consider /handoff",
               font=_font(FONT_BOLD, 12), fill=DB_AMBER, anchor="mm")

    # Right side: mini 5H + WK + cost
    mini = [
        ("5h", "5H", fh),
        ("wk", "WK", wk),
    ]
    for key, lab, win in mini:
        cx, cy, r, th = RING_GEOM["ctx"][key]
        _draw_mini_gauge(d, cx, cy, r, th, ring[key], lab,
                         uc._fmt_delta(win.remaining()) if win else "—")
    _draw_cost_panel(d, 300, 160, w - 10, h - 8, snap)


# Dynamic regions по mode — display.py ги ползва за инкрементален redraw.
# Съдържа (x0, y0, x1, y1) региони, които се обновяват на всеки tick.
# При смяна на mode (pick_focus_mode върне различно) display.py форсира пълен redraw.
BIG_DYN_REGIONS = {
    None: [  # calm: 3 ring-а ляво + cost panel дясно
        (28, 54, 122, 196),    # 5H ring + label + reset
        (152, 54, 248, 196),   # WK ring + label + reset
        # CTX ring top-arc stroke стърчи на ~6px над bbox (PIL arc width центрирана
        # на пътя) → y0 трябва да е ≤187 за да покрие (fresh-eyes F2).
        (82, 185, 198, 316),   # CTX ring + slug
        (302, 52, 470, 312),   # cost panel
    ],
    "5h": [
        (46, 60, 244, 316),    # голям ring + ETA + reset
        (316, 60, 454, 150),   # mini gauges WK/CTX
        (302, 160, 470, 312),  # cost panel
    ],
    "wk": [
        (46, 60, 244, 316),
        (316, 60, 454, 150),
        (302, 160, 470, 312),
    ],
    "ctx": [
        (46, 60, 244, 320),    # голям CTX ring + slug (y=290) + action hint (y=304..318)
        (316, 60, 454, 150),   # mini 5H/WK
        (302, 160, 470, 312),  # cost panel
    ],
}


def render_dashboard(usage, snap, w: int, h: int,
                     profile=None, session=None, mode=None,
                     ring_override=None, ctx_tip=None) -> Image.Image:
    """Dashboard кадър. Big (480x320) има 4 layout-а: calm (mode=None) + focus_5h/wk/ctx.

    `mode` се избира от pick_focus_mode(). Тук НЕ пресмятаме — приема mode-а, за да
    може display.py да държи hysteresis state между tick-овете.
    SmallTV (small, w<400) игнорира mode — винаги показва 2 ring-а (виж render_smalltv).

    `ring_override` ({"5h"|"wk": %, "ctx": tokens}) подменя показаната стойност на
    пръстена — дъга, цвят и число в центъра — за междинните кадри на анимацията.
    Всичко извън пръстена (ETA, аларма, hint-ове) остава по реалните данни. Само big.
    `ctx_tip` (0..1) рисува светещ връх в края на CTX дъгата — фаза на pulse-а.
    """
    _apply_theme(theme_for_now())
    img = Image.new("RGB", (w, h), DB_BG)
    d = ImageDraw.Draw(img)
    big = w >= 400

    fh = usage.five_hour if usage else None
    wk = usage.seven_day if usage else None
    fhp = fh.utilization if fh else None
    wkp = wk.utilization if wk else None
    models = snap.block.models if snap and snap.block else []

    breaches = alarm_breaches(usage)
    alarm = bool(breaches)
    hdr_fill = DB_RED if alarm else NAVY

    def fb(size):
        return _font(FONT_BOLD, size)

    def fr(size):
        return _font(FONT_REG, size)

    if big:
        _draw_big_header(d, w, 44, hdr_fill, alarm, breaches, models, profile)
        ring = ring_values(usage, session)
        ring.update(ring_override or {})
        dispatch = {
            "5h": _big_focus_5h,
            "wk": _big_focus_wk,
            "ctx": _big_focus_ctx,
        }
        (dispatch.get(mode) or _big_calm)(d, w, h, usage, snap, session, fh, wk, ring)
        if ctx_tip is not None and ring["ctx"]:
            _draw_ctx_tip(d, RING_GEOM[mode]["ctx"], ring["ctx"], ctx_tip)
    else:  # 240x240 (SmallTV)
        hh = 30
        d.rectangle([0, 0, w, hh], fill=hdr_fill)
        if alarm:
            _warn_tri(d, 13, hh // 2, 7)
            d.text((26, hh // 2), "LIMIT " + " ".join(breaches), font=fb(12),
                   fill=(255, 255, 255), anchor="lm")
        else:
            if profile and profile.email:
                d.text((8, hh // 2), ("! " if profile.mismatch_email else "") + profile.email,
                       font=fr(11), fill=L_RED if profile.mismatch_email else HEADER_TXT,
                       anchor="lm")
            else:
                d.text((8, hh // 2), "CLAUDE", font=fb(14), fill=HEADER_TXT, anchor="lm")
            d.text((w - 7, hh // 2), model_label(models), font=fb(12), fill=DB_AMBER, anchor="rm")

        # САМО пръстени (по-големи, за по-добра четимост) + reset време; без cost/tokens
        for cx, label, p, win in ((62, "5H", fhp, fh), (178, "WK", wkp, wk)):
            draw_ring(d, cx, 110, 50, 13, p, 28)
            d.text((cx, 176), label, font=fb(16), fill=TXT, anchor="ma")
            d.text((cx, 198), uc._fmt_delta(win.remaining()) if win else "--",
                   font=fr(13), fill=MUTED, anchor="ma")

    if alarm:  # червена рамка около целия екран
        bw = 6 if big else 5
        off = bw // 2
        d.rounded_rectangle([off, off, w - 1 - off, h - 1 - off], radius=10,
                            outline=DB_RED, width=bw)
    return img


def render_smalltv(usage, snap, bg=None, profile=None) -> Image.Image:
    """SmallTV 240x240 кадър (dashboard тема). `bg` се игнорира (light тема)."""
    return render_dashboard(usage, snap, 240, 240, profile=profile)


# --- SmallTV "DASH" — Turing layout-ът, свит до 240×240 ---
# Същите пръстени, палитра, тема (auto light/dark) и focus mode като Turing.
# Без cost панел (няма място) и без анимации (всеки кадър е JPEG във flash-а).
_S_HDR = 28
_S_GEOM = {
    None: {"5h": (60, 76, 36, 10), "wk": (180, 76, 36, 10), "ctx": (120, 189, 44, 12)},
    "focus_big": (84, 128, 64, 14),
    "focus_mini": ((198, 76, 26, 7), (198, 164, 26, 7)),
}


def _small_header(d, w: int, hdr_fill, alarm: bool, breaches, models, session,
                  profile) -> None:
    """Header: slug на проекта (или ! email при грешен акаунт) + модел. Alarm -> LIMIT."""
    hh = _S_HDR
    d.rectangle([0, 0, w, hh], fill=hdr_fill)
    if alarm:
        _warn_tri(d, 13, hh // 2, 7)
        d.text((26, hh // 2), "LIMIT " + " ".join(breaches), font=_font(FONT_BOLD, 12),
               fill=(255, 255, 255), anchor="lm")
        return
    if profile and profile.email and profile.mismatch_email:
        # грешният акаунт е по-важен от slug-а — 5H/WK са на друг човек
        d.text((8, hh // 2), ("! " + profile.email)[:22], font=_font(FONT_BOLD, 11),
               fill=L_RED, anchor="lm")
    else:
        slug = sc.display_slug(session.project_slug) if session else "CLAUDE USAGE"
        d.text((8, hh // 2), slug[:19], font=_font(FONT_BOLD, 13), fill=HEADER_TXT, anchor="lm")
    d.text((w - 7, hh // 2), model_label(models), font=_font(FONT_BOLD, 12),
           fill=DB_AMBER, anchor="rm")


def _small_calm(d, fh, wk, ring) -> None:
    """Calm: 5H + WK горе (с reset countdown), CTX по-голям долу — като Turing calm."""
    geo = _S_GEOM[None]
    for key, label, win in (("5h", "5H", fh), ("wk", "WK", wk)):
        cx, cy, r, th = geo[key]
        draw_ring(d, cx, cy, r, th, ring[key], pct_size=18)
        d.text((cx, cy + r + 6), label, font=_font(FONT_BOLD, 13), fill=TXT, anchor="ma")
        d.text((cx, cy + r + 22), uc._fmt_delta(win.remaining()) if win else "—",
               font=_font(FONT_REG, 11), fill=MUTED, anchor="ma")
    cx, cy, r, th = geo["ctx"]
    ctx_pct, ctx_col, ctx_val = _ctx_ring_look(ring["ctx"])
    _draw_big_ring(d, cx, cy, r, th, ctx_pct, ctx_col, ctx_val, 22, ctx_col)
    d.text((14, 226), "CTX", font=_font(FONT_BOLD, 13), fill=MUTED, anchor="lm")
    d.text((226, 226), f"/{sc.CTX_LIMIT // 1000}K", font=_font(FONT_REG, 11),
           fill=MUTED, anchor="rm")


def _small_focus(d, mode: str, fh, wk, ring) -> None:
    """Focus: голям пръстен ляво (5H/WK/CTX) + info отдолу + 2 mini gauge-а вдясно."""
    cx, cy, r, th = _S_GEOM["focus_big"]
    label = {"5h": "5H", "wk": "WK", "ctx": "CTX"}[mode]
    d.text((cx, _S_HDR + 8), label, font=_font(FONT_BOLD, 13), fill=MUTED, anchor="ma")

    if mode == "ctx":
        ctx_pct, ctx_col, ctx_val = _ctx_ring_look(ring["ctx"])
        _draw_big_ring(d, cx, cy, r, th, ctx_pct, ctx_col, ctx_val, 32, ctx_col)
        d.text((cx, 204), f"limit {sc.CTX_LIMIT // 1000}K", font=_font(FONT_REG, 11),
               fill=MUTED, anchor="ma")
        tok = ring["ctx"] or 0
        st = sc.status_for(tok)
        hint = {"critical": "RESTART", "warn": "wrap up soon"}.get(st, "ok")
        d.text((cx, 220), hint, font=_font(FONT_BOLD, 12),
               fill=_ctx_status_color(st), anchor="ma")
    else:
        win, total = (fh, 300.0) if mode == "5h" else (wk, 7 * 24 * 60.0)
        shown = ring[mode]
        _draw_big_ring(d, cx, cy, r, th, shown, _ring_color(shown),
                       f"{shown:.0f}%" if shown is not None else "—", 32)
        if win and win.resets_at:
            d.text((cx, 204), f"reset in {uc._fmt_delta(win.remaining())}",
                   font=_font(FONT_REG, 11), fill=MUTED, anchor="ma")
        win_pct = win.utilization if win else None
        eta = _eta_min_to_pct(win, total, ALARM_PCT)
        if win_pct is not None and win_pct >= ALARM_PCT:
            eta_s, eta_col = "ALARM ACTIVE", DB_RED
        elif eta is None:
            eta_s, eta_col = "ETA —", MUTED
        else:
            eta_s = f"{ALARM_PCT}% in {_fmt_eta_short(eta)}"
            eta_col = DB_RED if eta < 30 else DB_AMBER if eta < 120 else MUTED
        d.text((cx, 220), eta_s, font=_font(FONT_BOLD, 12), fill=eta_col, anchor="ma")

    # mini gauge-ите: другите два пръстена (ред 5H → WK → CTX)
    tok = ring["ctx"]
    minis = {
        "5h": (ring["5h"], "5H", uc._fmt_delta(fh.remaining()) if fh else "—"),
        "wk": (ring["wk"], "WK", uc._fmt_delta(wk.remaining()) if wk else "—"),
        "ctx": (_ctx_mini_pct(tok), "CTX", f"{tok // 1000}K" if tok is not None else "—"),
    }
    for (mx, my, mr, mth), key in zip(_S_GEOM["focus_mini"], [k for k in minis if k != mode]):
        pct, lab, sub = minis[key]
        _draw_mini_gauge(d, mx, my, mr, mth, pct, lab, sub)


def render_smalltv_dash(usage, snap, session=None, profile=None, mode=None) -> Image.Image:
    """SmallTV 240×240 в стила на Turing: пръстени, auto тема, focus mode (mode от
    pick_focus_mode — hysteresis state-ът се държи в display_smalltv)."""
    _apply_theme(theme_for_now())
    w = h = 240
    img = Image.new("RGB", (w, h), DB_BG)
    d = ImageDraw.Draw(img)
    fh = usage.five_hour if usage else None
    wk = usage.seven_day if usage else None
    models = snap.block.models if snap and snap.block else []
    if not models and session and getattr(session, "model", None):
        models = [session.model]  # ccusage мълчи -> моделът от сесията
    breaches = alarm_breaches(usage)
    alarm = bool(breaches)

    _small_header(d, w, DB_RED if alarm else NAVY, alarm, breaches, models, session, profile)
    ring = ring_values(usage, session)
    if mode in ("5h", "wk", "ctx"):
        _small_focus(d, mode, fh, wk, ring)
    else:
        _small_calm(d, fh, wk, ring)

    if alarm:
        d.rounded_rectangle([2, 2, w - 3, h - 3], radius=8, outline=DB_RED, width=5)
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


def _lenti_bar(d, x, y, w, h, frac, color, red=False, cells=15, seg=4, gap=2) -> None:
    """Segmented "лента": рамка + track фон + плътни сегменти до frac.

    Празната част е само тъмен track (без outline-нати клетки, за разлика от
    draw_segmented). Клетките се събират в (w-4)px съдържание: за w=92, cells=15
    (15·4 + 14·2 = 88 = 92-4). При смяна на ширината подай подходящ cells.
    """
    border = L_REDBORDER if red else L_BORDER
    track = L_REDBG if red else L_TRACK
    d.rounded_rectangle([x, y, x + w - 1, y + h - 1], radius=2, outline=border, fill=track, width=1)
    ix, iy, ih = x + 2, y + 2, h - 4  # 1px рамка + 1px padding
    filled = int(round(max(0.0, min(1.0, frac)) * cells))
    for i in range(filled):
        cx0 = ix + i * (seg + gap)
        d.rectangle([cx0, iy, cx0 + seg - 1, iy + ih - 1], fill=color)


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
    ctx_status = sc.status_for(tok) if tok is not None else None
    models = snap.block.models if snap and snap.block else []
    slug = sc.display_slug(session.project_slug) if session else "no session"

    breaches = alarm_breaches(usage)      # 5H/WK ≥ ALARM_PCT
    alarm = bool(breaches)
    critical = (tok is not None and tok >= sc.CTX_LIMIT) and not alarm  # alarm печели

    # --- header (пада под banner-а при alarm) ---
    if alarm:
        d.rectangle([15, 8, 225, 30], fill=L_RED)
        d.text((21, 19), "■ LIMIT ALARM", font=fb(13), fill=L_BG, anchor="lm")
        names = [n for n, p in (("5H", fhp), ("WK", wkp))
                 if p is not None and p >= ALARM_PCT]
        d.text((219, 19), f"{'·'.join(names)} ≥ {ALARM_PCT}%",
               font=fb(10), fill=L_BG, anchor="rm")
        hy, dy, rows_y = 46, 56, (82, 142, 202)
    else:  # critical вече няма strip → същото разстояние като normal
        hy, dy, rows_y = 17, 28, (66, 134, 202)

    d.text((10, hy), (">_ " + slug)[:20], font=fb(12), fill=L_TXT, anchor="lm")
    d.text((230, hy), model_label(models).upper(), font=fb(10), fill=L_AMBER, anchor="rm")
    d.line([10, dy, 230, dy], fill=L_BORDER, width=1)

    # --- 3 gauge ленти: label + лента + голямо число + под него countdown/лимит ---
    # 5H/WK subtext = колко остава до reset на брояча; CTX = лимит (или RESTART при crit).
    ctx_col = _l_ctx_color(ctx_status)
    ctx_frac = min(1.0, tok / max(sc.CTX_LIMIT, 1)) if tok is not None else 0.0
    ctx_val = f"{tok // 1000}K" if tok is not None else "--"
    if critical:
        ctx_sub = "RESTART"
    elif tok is not None:
        ctx_sub = f"/{sc.CTX_LIMIT // 1000}K"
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
        _lenti_bar(d, 44, y - 16, 92, 16, frac, color, red=(color == L_RED))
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
