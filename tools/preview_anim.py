#!/usr/bin/env python
"""Offline preview на анимацията на пръстените (без дисплей) -> work/anim-preview/*.png.

Минава през истинските display.render / display.push_ring_delta с FakeLcd, който
рисува върху PIL canvas и записва всяко DisplayPILImage (box + байтове). След всяка
delta проверява, че canvas-ът е пиксел по пиксел целевият кадър — иначе нещо на
екрана би останало недорисувано.

    .venv\\Scripts\\python.exe tools\\preview_anim.py [dark|light]
"""
import os
import sys
from datetime import datetime, timedelta, timezone

from PIL import Image, ImageChops, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

THEME = sys.argv[1] if len(sys.argv) > 1 else "dark"
os.environ["CLAUDE_USAGE_THEME"] = THEME

import ccusage_client as cc  # noqa: E402
import display as d  # noqa: E402
import profile_client as pc  # noqa: E402
import render as R  # noqa: E402
import session_client as sc  # noqa: E402
import usage_client as uc  # noqa: E402

OUT_DIR = os.path.join(ROOT, "work", "anim-preview")
FULL_BYTES = 480 * 320 * 2  # RGB565
MAGENTA = (255, 0, 200)

_PROFILE = pc.Profile(email="you@example.com", full_name="", org_name="")
d.pc.get_profile = lambda: _PROFILE  # без HTTP към /api/oauth/profile

NOW = datetime.now(timezone.utc)
SNAP = cc.Snapshot(
    has_active_block=True,
    block=cc.ActiveBlock(cost_usd=12.34, total_tokens=3_700_000, elapsed_pct=40.0,
                         remaining_min=284, projected_cost=64.0, projected_tokens=9_000_000,
                         burn_cost_per_hour=12.9, models=["claude-opus-4-8"]),
    daily=cc.DailySnapshot(today_cost=33.77, today_tokens=41_000_000,
                           week_cost=80.6, week_tokens=94_000_000),
    generated_at=NOW)


def usage_of(p5, pwk):
    return uc.Usage(five_hour=uc.UsageWindow(p5, NOW + timedelta(hours=2, minutes=13)),
                    seven_day=uc.UsageWindow(pwk, NOW + timedelta(days=3, hours=4)),
                    generated_at=NOW)


def session_of(tok, sid="preview-a"):
    return sc.SessionCtx(tokens=int(tok),
                         project_slug="D--Projects-personal-projects-claude-code-usage-monitoring",
                         session_id=sid, updated_at=NOW, model="claude-opus-4-8")


class FakeLcd:
    """Минимумът от LcdCommRevA, който display.render ползва: DisplayPILImage."""

    def __init__(self):
        self.canvas = Image.new("RGB", (480, 320), (0, 0, 0))
        self.sent = []

    def DisplayPILImage(self, img, x=0, y=0):
        self.canvas.paste(img, (x, y))
        self.sent.append((x, y, x + img.width, y + img.height))


def kb(nbytes):
    return f"{nbytes / 1024:.1f} KB"


def box_bytes(box):
    return (box[2] - box[0]) * (box[3] - box[1]) * 2


def mismatch(img_a, img_b):
    """Bbox на разликата или None. None = пиксел по пиксел еднакви."""
    return ImageChops.difference(img_a, img_b).getbbox()


def font(size, bold=False):
    return R._font(R.FONT_BOLD if bold else R.FONT_REG, size)


def panel(frames, title, subtitle):
    """Хоризонтален ред от (img, boxes, [редове текст]) — box-овете в розово."""
    gap, top, foot = 12, 54, 92
    W = len(frames) * 480 + (len(frames) + 1) * gap
    out = Image.new("RGB", (W, top + 320 + foot), (250, 250, 252))
    dr = ImageDraw.Draw(out)
    dr.text((gap, 8), title, font=font(18, True), fill=(20, 24, 34))
    dr.text((gap, 32), subtitle, font=font(13), fill=(90, 98, 112))
    for i, (img, boxes, lines) in enumerate(frames):
        tile = img.copy()
        td = ImageDraw.Draw(tile)
        for b in boxes:
            td.rectangle([b[0], b[1], b[2] - 1, b[3] - 1], outline=MAGENTA, width=2)
        px = gap + i * (480 + gap)
        out.paste(tile, (px, top))
        for j, line in enumerate(lines):
            dr.text((px + 2, top + 326 + j * 16), line, font=font(13, j == 0),
                    fill=(20, 24, 34) if j == 0 else (90, 98, 112))
    return out


def stack(rows, name):
    W = max(r.width for r in rows)
    out = Image.new("RGB", (W, sum(r.height for r in rows) + 12 * (len(rows) - 1)),
                    (225, 228, 234))
    y = 0
    for r in rows:
        out.paste(r, (0, y))
        y += r.height + 12
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, name)
    out.save(path)
    return path


# --- Срез 1: междинна стойност + dirty rects спрямо огледалото ---

def delta_row(title, usage, session, override):
    """Пълен кадър по реалните данни, после push_ring_delta към кадър с `override`."""
    lcd = FakeLcd()
    d.render(lcd, usage, SNAP, session)  # пълен кадър -> lcd._dash_frame
    mode = lcd._dash_mode
    before = lcd.canvas.copy()
    target = R.render_dashboard(usage, SNAP, 480, 320, profile=_PROFILE, session=session,
                                mode=mode, ring_override=override)
    lcd.sent.clear()
    boxes = d.push_ring_delta(lcd, target, mode, list(override))
    bad = mismatch(lcd.canvas, target)
    mirror_bad = mismatch(lcd.canvas, lcd._dash_frame)
    assert bad is None, f"{title}: canvas != целевия кадър в {bad}"
    assert mirror_bad is None, f"{title}: огледалото != canvas в {mirror_bad}"
    sent = sum(box_bytes(b) for b in boxes)
    regions = sum(box_bytes(b) for b in R.BIG_DYN_REGIONS[mode])
    lines_before = [f"преди — mode {mode or 'calm'}", "пълен кадър (огледалото)", ""]
    lines_after = [f"след — override {fmt_override(override)}",
                   f"{len(boxes)} rect-а, общо {kb(sent)}",
                   f"  срещу BIG_DYN_REGIONS {kb(regions)} / пълен кадър {kb(FULL_BYTES)}"]
    lines_after += ["  " + "   ".join(f"{b[2] - b[0]}×{b[3] - b[1]}={kb(box_bytes(b))}"
                                       for b in boxes[i:i + 3])
                    for i in range(0, len(boxes), 3)]
    print(f"{title}: {len(boxes)} rects, {sent} B, canvas==target OK")
    return panel([(before, [], lines_before), (lcd.canvas, boxes, lines_after)], title,
                 "розово = пратените dirty rect-ове (анулус и център поотделно); "
                 "canvas след тях = целевия кадър пиксел по пиксел")


def fmt_override(ov):
    return ", ".join(f"{k}={v // 1000}K" if k == "ctx" else f"{k}={v:.0f}%"
                     for k, v in ov.items())


def slice1():
    lim = sc.CTX_LIMIT
    rows = [
        delta_row("calm — и трите пръстена наведнъж (WK прекосява 70% -> цялата дъга)",
                  usage_of(39, 60), session_of(0.25 * lim),
                  {"5h": 64.0, "wk": 85.0, "ctx": int(0.40 * lim)}),
        delta_row("focus 5h — голям ring надолу 88% -> 73% (цветът остава)",
                  usage_of(88, 40), session_of(0.30 * lim), {"5h": 73.0}),
        delta_row("focus wk — голям ring 87% -> 62% (прекосява 70% -> цялата дъга)",
                  usage_of(30, 87), session_of(0.20 * lim), {"wk": 62.0}),
        delta_row("focus ctx — голям ring +10% от LIMIT",
                  usage_of(30, 20), session_of(sc.CTX_WARN + 7_000),
                  {"ctx": int(sc.CTX_WARN + 7_000 + 0.10 * lim)}),
    ]
    return stack(rows, f"slice1_dirty_rects_{THEME}.png")


if __name__ == "__main__":
    print(f"CTX_WARN={sc.CTX_WARN} CTX_LIMIT={sc.CTX_LIMIT} "
          f"FOCUS_CTX_ENTER={R.FOCUS_CTX_ENTER} theme={THEME}")
    print("wrote", slice1())
