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


def _ring_ink(geom, with_tip):
    """L картина с всичко, което анимацията може да нарисува за пръстена: пълната дъга
    и (за CTX) върха на pulse-а при glow=1 на всеки ъгъл."""
    import math
    cx, cy, r, th = geom
    im = Image.new("L", (480, 320), 0)
    dr = ImageDraw.Draw(im)
    R._aa_ring(dr, cx, cy, r, th, 100, 255, 255)
    if with_tip:
        rad, rr = th * 0.65, r + 0.5 - th / 2
        for i in range(1001):
            ang = math.radians(-90 + i * 0.36)
            R._aa_disk(dr, cx + 0.5 + rr * math.cos(ang), cy + 0.5 + rr * math.sin(ang),
                       rad, 255)
    return im


def assert_ink_covered():
    """Всичко, което анимацията рисува, е (1) в маската на пръстена — иначе не се
    праща, и (2) в BIG_DYN_REGIONS — иначе обикновеният тик не го поправя."""
    for mode, rings in R.RING_GEOM.items():
        for key, geom in rings.items():
            ink = _ring_ink(geom, key == "ctx")
            mask = ImageChops.lighter(*d._ring_masks(geom))
            out = ImageChops.subtract(ink, mask).getbbox()
            assert out is None, f"{mode}/{key}: нарисувано извън маската в {out}"
            box = ink.getbbox()
            assert any(x0 <= box[0] and y0 <= box[1] and box[2] <= x1 and box[3] <= y1
                       for x0, y0, x1, y1 in R.BIG_DYN_REGIONS[mode]), (mode, key, box)
    print("пръстен + връх: в маската и в BIG_DYN_REGIONS OK")


def slice1():
    assert_ink_covered()
    lim = sc.ctx_limit(session_of(0))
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


# --- Срез 2: sweep — два тика през истинския display.render ---

class _Recorder:
    """Подменя time.sleep в display: преди всяка sweep стъпка снима canvas-а."""

    def __init__(self, lcd):
        self.lcd = lcd
        self.shots = []      # (canvas след предишната стъпка, box-ове пратени в нея)
        self.sleeps = []
        self._mark = 0

    def sleep(self, sec):
        self.sleeps.append(sec)
        self.snap()

    def snap(self):
        self.shots.append((self.lcd.canvas.copy(), self.lcd.sent[self._mark:]))
        self._mark = len(self.lcd.sent)


def two_ticks(tick1, tick2):
    """Тик 1 (база) и тик 2 (тригерът). Връща (lcd, recorder, mode2)."""
    lcd = FakeLcd()
    with no_sleep():
        d.render(lcd, *tick1)
    lcd.sent.clear()
    rec = _Recorder(lcd)
    real_sleep = d.time.sleep
    d.time.sleep = rec.sleep
    try:
        d.render(lcd, *tick2)
    finally:
        d.time.sleep = real_sleep
    rec.snap()  # след последната стъпка
    target = R.render_dashboard(tick2[0], tick2[1], 480, 320, profile=_PROFILE,
                                session=tick2[2], mode=lcd._dash_mode)
    assert_rings(lcd, target, "след тик 2")
    return lcd, rec


def assert_rings(lcd, target, what):
    """Пръстените на canvas-а трябва да са точно `target`. Разлика извън тях е регион,
    който BIG_DYN_REGIONS не покрива — предупреждение, не грешка на анимацията."""
    mode = lcd._dash_mode
    assert mismatch(lcd.canvas, lcd._dash_frame) is None, "огледалото се е разминало"
    rings = Image.new("L", (480, 320), 0)
    for geom in R.RING_GEOM[mode].values():
        for mask in d._ring_masks(geom):
            rings = ImageChops.lighter(rings, mask)
    full = Image.new("RGB", (480, 320))
    bad_ring = mismatch(Image.composite(lcd.canvas, full, rings),
                        Image.composite(target, full, rings))
    assert bad_ring is None, f"пръстен != очаквания кадър {what} в {bad_ring}"
    bad = mismatch(lcd.canvas, target)
    if bad:
        print(f"  WARN извън пръстените canvas != реалния кадър в {bad} "
              f"(BIG_DYN_REGIONS[{mode!r}] не го покрива)")


class no_sleep:
    """Тиковете без чакане (sweep-ът при старт във focus mode иначе спи 1.5 s)."""

    def __enter__(self):
        self._real = d.time.sleep
        d.time.sleep = lambda sec: None

    def __exit__(self, *exc):
        d.time.sleep = self._real


def sweep_row(title, tick1, tick2, crop, scale=1):
    lcd, rec = two_ticks(tick1, tick2)
    steps = len(rec.sleeps)
    assert steps == d.SWEEP_STEPS, f"{title}: очаквах sweep, стъпки={steps}"
    frames, labels, total = [], [], 0
    x0, y0, x1, y1 = crop
    for i, (img, boxes) in enumerate(rec.shots):
        tile = img.copy()
        td = ImageDraw.Draw(tile)
        if i:
            for b in boxes:
                td.rectangle([b[0], b[1], b[2] - 1, b[3] - 1], outline=MAGENTA, width=2)
        tile = tile.crop(crop)
        if scale != 1:
            tile = tile.resize(((x1 - x0) * scale, (y1 - y0) * scale), Image.NEAREST)
        frames.append(tile)
        nb = sum(box_bytes(b) for b in boxes)
        if i == 0:
            labels.append(["тик 2", "начален кадър", f"{kb(nb)}"])
        else:
            total += nb
            labels.append([f"стъпка {i}/{steps}", f"{len(boxes)} rect, {kb(nb)}",
                           f"~{nb / 77_000 * 1000:.0f} ms @77KB/s"])
    print(f"{title}: sweep {steps} стъпки, общо {total} B, пръстените == реалния кадър OK")
    return strip(frames, labels, title,
                 f"{steps}×{d.SWEEP_STEP_SEC * 1000:.0f} ms, quad ease-out · розово = "
                 f"пратеното в стъпката · sweep общо {kb(total)} · след тика пръстените = "
                 f"реалния кадър пиксел по пиксел")


def strip(tiles, labels, title, subtitle):
    gap, top, foot = 10, 54, 58
    tw, th = tiles[0].size
    out = Image.new("RGB", (len(tiles) * tw + (len(tiles) + 1) * gap, top + th + foot),
                    (250, 250, 252))
    dr = ImageDraw.Draw(out)
    dr.text((gap, 8), title, font=font(18, True), fill=(20, 24, 34))
    dr.text((gap, 32), subtitle, font=font(12), fill=(90, 98, 112))
    for i, (tile, lines) in enumerate(zip(tiles, labels)):
        px = gap + i * (tw + gap)
        out.paste(tile, (px, top))
        for j, line in enumerate(lines):
            dr.text((px + 2, top + th + 4 + j * 16), line, font=font(12, j == 0),
                    fill=(20, 24, 34) if j == 0 else (90, 98, 112))
    return out


def instant_case(title, tick1, tick2):
    lcd, rec = two_ticks(tick1, tick2)
    assert not rec.sleeps, f"{title}: очаквах instant, има {len(rec.sleeps)} стъпки"
    line = f"instant OK — {title}: {len(lcd.sent)} DisplayPILImage, без sweep"
    print(line)
    return line


def text_panel(title, lines):
    out = Image.new("RGB", (1200, 46 + 18 * len(lines)), (250, 250, 252))
    dr = ImageDraw.Draw(out)
    dr.text((10, 8), title, font=font(18, True), fill=(20, 24, 34))
    for i, line in enumerate(lines):
        dr.text((10, 38 + 18 * i), line, font=font(13), fill=(20, 24, 34))
    return out


def slice2():
    lim = sc.ctx_limit(session_of(0))
    A, B = "preview-a", "preview-b"
    calm_left = (20, 50, 260, 200)
    big = (40, 44, 252, 300)
    calm_ctx = (78, 186, 202, 302)
    t = lambda p5, pwk, tok, sid=A: (usage_of(p5, pwk), SNAP,  # noqa: E731
                                     session_of(tok, sid) if tok is not None else None)
    rows = [
        sweep_row("calm 5H 40% -> 65% (скок 25 т.)", t(40, 20, 0.2 * lim),
                  t(65, 20, 0.2 * lim), calm_left, 2),
        sweep_row("calm CTX надолу след /compact (същата сесия) -> 0K",
                  t(30, 20, R.FOCUS_CTX_ENTER - 10_000), t(30, 20, 0), calm_ctx, 2),
        sweep_row("влизане във focus 5h: пълен кадър с пръстена на 0, после 0 -> 88%",
                  t(80, 20, 0.2 * lim), t(88, 20, 0.2 * lim), big),
        sweep_row("влизане в ctx focus (същата сесия): CTX от calm стойността -> новата",
                  t(30, 20, R.FOCUS_CTX_ENTER - 0.06 * lim),
                  t(30, 20, R.FOCUS_CTX_ENTER + 0.02 * lim), big),
    ]
    instants = [
        instant_case("calm 5H 40% -> 45% (под 10 т.)", t(40, 20, 0.2 * lim),
                     t(45, 20, 0.2 * lim)),
        instant_case("calm CTX скок над 10% от LIMIT, ДРУГА сесия", t(30, 20, 0.05 * lim),
                     t(30, 20, R.FOCUS_CTX_ENTER - 10_000, B)),
        instant_case("влизане в ctx focus от ДРУГА сесия", t(30, 20, 0.1 * lim),
                     t(30, 20, R.FOCUS_CTX_ENTER + 0.02 * lim, B)),
        instant_case("излизане от focus 5h към calm (5H reset 88% -> 0%)",
                     t(88, 20, 0.2 * lim), t(0, 20, 0.2 * lim)),
        instant_case("mini WK във focus 5h скача 20% -> 60% (mini = instant)",
                     t(88, 20, 0.2 * lim), t(88, 60, 0.2 * lim)),
        instant_case("сесията изчезва (stale) и се връща", t(30, 20, None),
                     t(30, 20, R.FOCUS_CTX_ENTER - 10_000)),
    ]
    rows.append(text_panel("instant сценарии (тик 2 без sweep)", instants))
    return stack(rows, f"slice2_sweep_{THEME}.png")


# --- Срез 3: pulse на върха на CTX дъгата ---

def pulse_row(title, tick1, tick2, crop, scale=1):
    """Тик 1 + тик 2 (расте над WARN) -> PULSE_PHASES извиквания на animate(), после
    тик 3 със същите tokens (не расте) -> върхът се връща в нормалния вид."""
    lcd = FakeLcd()
    with no_sleep():
        d.render(lcd, *tick1)
        d.render(lcd, *tick2)
    assert lcd._pulse_on, f"{title}: очаквах pulse"
    usage, snap, session = tick2
    mode = lcd._dash_mode
    shots = [(lcd.canvas.copy(), [], d._pulse_glow(lcd._pulse_phase))]
    for _ in range(d.PULSE_PHASES):
        lcd._pulse_due = 0.0  # фазата е дошла
        mark = len(lcd.sent)
        wait = d.animate(lcd)
        assert wait is not None and wait >= 0, f"{title}: animate() върна {wait}"
        glow = d._pulse_glow(lcd._pulse_phase)
        assert_rings(lcd, R.render_dashboard(usage, snap, 480, 320, profile=_PROFILE,
                                             session=session, mode=mode, ctx_tip=glow),
                     f"във фаза {lcd._pulse_phase}")
        shots.append((lcd.canvas.copy(), lcd.sent[mark:], glow))
    mark = len(lcd.sent)
    with no_sleep():
        d.render(lcd, *tick2)  # тик 3: същите tokens -> не расте -> без pulse
    assert not lcd._pulse_on and d.animate(lcd) is None, f"{title}: pulse не спря"
    assert_rings(lcd, R.render_dashboard(usage, snap, 480, 320, profile=_PROFILE,
                                         session=session, mode=mode), "след спиране")
    shots.append((lcd.canvas.copy(), [], None))

    x0, y0, x1, y1 = crop
    tiles, labels, sizes = [], [], []
    for i, (img, boxes, glow) in enumerate(shots):
        tile = img.copy()
        td = ImageDraw.Draw(tile)
        for b in boxes:
            td.rectangle([b[0], b[1], b[2] - 1, b[3] - 1], outline=MAGENTA, width=1)
        tile = tile.crop(crop)
        if scale != 1:
            tile = tile.resize(((x1 - x0) * scale, (y1 - y0) * scale), Image.NEAREST)
        tiles.append(tile)
        nb = sum(box_bytes(b) for b in boxes)
        if i == 0:
            labels.append(["тик 2", f"glow {glow:.2f}", "pulse ON"])
        elif glow is None:
            labels.append(["тик 3", "не расте", "нормален връх"])
        else:
            sizes.append(nb)
            labels.append([f"фаза {i}", f"glow {glow:.2f}", f"{len(boxes)} rect, {kb(nb)}"])
    print(f"{title}: {d.PULSE_PHASES} фази, {min(sizes)}..{max(sizes)} B/фаза, "
          f"пръстените == очаквания кадър OK, спира OK")
    period = d.PULSE_PHASES * d.PULSE_PHASE_SEC
    return strip(tiles, labels, title,
                 f"{d.PULSE_PHASES}×{d.PULSE_PHASE_SEC * 1000:.0f} ms ≈ {1 / period:.2f} Hz · "
                 f"розово = пратеното от animate() · {min(sizes) / 1024:.1f}–"
                 f"{max(sizes) / 1024:.1f} KB/фаза · цвят = статусът на CTX")


def no_pulse_case(title, tick1, tick2):
    lcd = FakeLcd()
    with no_sleep():
        d.render(lcd, *tick1)
        d.render(lcd, *tick2)
    assert not lcd._pulse_on and d.animate(lcd) is None, f"{title}: неочакван pulse"
    line = f"без pulse OK — {title}"
    print(line)
    return line


def slice3():
    A, B = "preview-a", "preview-b"
    warn, lim = sc.CTX_WARN, sc.ctx_limit(session_of(0))
    t = lambda p5, pwk, tok, sid=A: (usage_of(p5, pwk), SNAP,  # noqa: E731
                                     session_of(tok, sid))
    rows = [
        pulse_row(f"ctx focus, {(warn + 40_000) // 1000}K -> {(warn + 47_000) // 1000}K "
                  f"(warn, кехлибар)", t(30, 20, warn + 40_000), t(30, 20, warn + 47_000),
                  (40, 44, 252, 300)),
        pulse_row(f"ctx focus, critical {(lim + 5_000) // 1000}K -> "
                  f"{(lim + 9_000) // 1000}K (червено)",
                  t(30, 20, lim + 5_000), t(30, 20, lim + 9_000), (40, 44, 252, 300)),
        pulse_row("focus 5h, CTX mini расте над WARN (×3)", t(88, 20, warn + 40_000),
                  t(88, 20, warn + 47_000), (395, 60, 455, 120), 3),
    ]
    rows.append(text_panel("без pulse (animate() връща None до следващия тик)", [
        no_pulse_case("расте, но под CTX_WARN", t(30, 20, warn - 30_000),
                      t(30, 20, warn - 20_000)),
        no_pulse_case("над WARN, но не расте", t(30, 20, warn + 40_000),
                      t(30, 20, warn + 40_000)),
        no_pulse_case("над WARN и пада", t(30, 20, warn + 40_000), t(30, 20, warn + 10_000)),
        no_pulse_case("над WARN, расте, но ДРУГА сесия", t(30, 20, warn + 40_000),
                      t(30, 20, warn + 47_000, B)),
    ]))
    return stack(rows, f"slice3_pulse_{THEME}.png")


if __name__ == "__main__":
    print(f"CTX_WARN={sc.CTX_WARN} LIMIT={sc.ctx_limit(session_of(0))} "
          f"FOCUS_CTX_ENTER={R.FOCUS_CTX_ENTER} theme={THEME}")
    print("wrote", slice1())
    print("wrote", slice2())
    print("wrote", slice3())
