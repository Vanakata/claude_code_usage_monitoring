"""Screensaver анимацията: гъбите от Canva тапетите, които „дишат“, сред плаващи спори.

Чист рендер като render.py: кадърът е функция само на времето `t` (секунди от
началото на screensaver-а) и размера. Единственото I/O е зареждането на сцените от
assets/screensaver/*.jpg (кеширано). Няма ли сцени, `available()` е False и
run.py минава направо на черен екран, както беше преди.

  - Turing (480×320): display.saver_step() рисува frame(t) между тиковете и праща
    само променените плочки (dirty_tiles), защото черният фон не се мени.
  - SmallTV (240×240): gif_bytes() прави един зациклен GIF, който се качва веднъж при
    заспиване. ESP-то го върти само, без повече трафик и без износване на flash-а.
"""
import glob
import io
import math
import os
import random

from PIL import Image, ImageChops, ImageDraw, ImageFilter

HERE = os.path.dirname(os.path.abspath(__file__))
SAVER_DIR = os.path.join(HERE, "assets", "screensaver")
SCENE_SIZE = (720, 480)  # формат на сцените в SAVER_DIR (tools/import_screensaver.py)

SCENE_SEC = 9.0       # колко стои всяка гъба (вкл. преливането към следващата)
FADE_SEC = 2.0        # crossfade към следващата сцена
BREATH_SEC = 4.5      # период на „дишането“
BREATH_ZOOM = 0.025   # +2.5% мащаб на вдишване
BOB_FRAC = 0.012      # вертикално поклащане, част от височината
SPORES = 22
SPORE_COLORS = ((120, 220, 230), (255, 214, 160), (200, 240, 255))

_scenes: dict = {}    # (path, mtime) -> Image
_bases: dict = {}     # (path, w, h) -> изрязаната сцена в целевия aspect


def scene_paths() -> list:
    return sorted(glob.glob(os.path.join(SAVER_DIR, "*.jpg"))
                  + glob.glob(os.path.join(SAVER_DIR, "*.png")))


def available() -> bool:
    return bool(scene_paths())


def _load(path: str) -> Image.Image:
    key = (path, os.path.getmtime(path))
    img = _scenes.get(key)
    if img is None:
        img = Image.open(path).convert("RGB")
        if img.size != SCENE_SIZE:  # ръчно пусната картинка — режем като import-а
            w, h = img.size
            tw, th = SCENE_SIZE
            cw, ch = (h * tw // th, h) if w * th > h * tw else (w, w * th // tw)
            l, t = (w - cw) // 2, (h - ch) // 2
            img = img.crop((l, t, l + cw, t + ch)).resize(SCENE_SIZE, Image.LANCZOS)
        _scenes[key] = img
    return img


def _base(path: str, w: int, h: int) -> Image.Image:
    """Сцената, изрязана по центъра до aspect-а на дисплея (още в 720-та резолюция)."""
    key = (path, w, h)
    img = _bases.get(key)
    if img is None:
        src = _load(path)
        sw, sh = src.size
        if w * sh > h * sw:
            cw, ch = sw, sw * h // w
        else:
            cw, ch = sh * w // h, sh
        l, t = (sw - cw) // 2, (sh - ch) // 2
        img = src.crop((l, t, l + cw, t + ch))
        _bases[key] = img
    return img


def _breathing(base: Image.Image, t: float, w: int, h: int) -> Image.Image:
    """Мащаб + поклащане: zoom към центъра, леко вдигане на вдишване."""
    ph = math.sin(2 * math.pi * t / BREATH_SEC)
    # базовият zoom оставя поле за поклащането, иначе box-ът излиза извън картинката
    zoom = 1.0 + 2 * BOB_FRAC + BREATH_ZOOM * (0.5 + 0.5 * ph)
    bw, bh = base.size
    cw, ch = bw / zoom, bh / zoom
    dy = BOB_FRAC * bh * ph
    l = (bw - cw) / 2
    top = min(max(0.0, (bh - ch) / 2 + dy), bh - ch)
    return base.resize((w, h), Image.BILINEAR, box=(l, top, l + cw, top + ch))


def _spores(t: float, w: int, h: int, seed: int = 7, period: float | None = None) -> Image.Image:
    """Слой с плаващи нагоре светли спори (детерминирани по seed, функция на t).

    С `period` всяко движение е цяло число цикли в него -> зациклен GIF без скок.
    """
    layer = Image.new("RGB", (w, h), (0, 0, 0))
    d = ImageDraw.Draw(layer)
    rng = random.Random(seed)
    unit = min(w, h)
    for _ in range(SPORES):
        x0 = rng.uniform(0, w)
        y0 = rng.uniform(0, h)
        speed = rng.uniform(0.025, 0.07) * unit   # px/s
        sway = rng.uniform(0.01, 0.03) * unit
        sway_hz = rng.uniform(0.08, 0.2)
        phase = rng.uniform(0, 2 * math.pi)
        r = rng.uniform(0.004, 0.011) * unit
        color = SPORE_COLORS[rng.randrange(len(SPORE_COLORS))]
        span = h + 4 * r
        tw_hz = 0.35
        if period:  # закръгляме честотите до цели цикли в period-а
            # в кратък GIF дрейфът се закръгля до 0: спорите само се люшкат и трептят
            speed = round(speed * period / span) * span / period
            sway_hz = max(1, round(sway_hz * period)) / period
            tw_hz = max(1, round(tw_hz * period)) / period
        y = (y0 - speed * t) % span - 2 * r
        x = x0 + sway * math.sin(2 * math.pi * sway_hz * t + phase)
        tw = 0.55 + 0.45 * math.sin(2 * math.pi * tw_hz * t + phase)  # трептене
        c = tuple(int(v * tw) for v in color)
        d.ellipse((x - r, y - r, x + r, y + r), fill=c)
    glow = layer.filter(ImageFilter.GaussianBlur(max(1.0, unit / 120)))
    return ImageChops.add(glow, layer.filter(ImageFilter.GaussianBlur(0.6)))


def frame(t: float, w: int, h: int) -> Image.Image | None:
    """Кадърът в момент t (s). None ако няма сцени."""
    paths = scene_paths()
    if not paths:
        return None
    n = len(paths)
    i = int(t // SCENE_SEC) % n
    u = t % SCENE_SEC
    img = _breathing(_base(paths[i], w, h), t, w, h)
    if n > 1 and u > SCENE_SEC - FADE_SEC:
        a = (u - (SCENE_SEC - FADE_SEC)) / FADE_SEC
        a = a * a * (3 - 2 * a)  # smoothstep
        nxt = _breathing(_base(paths[(i + 1) % n], w, h), t, w, h)
        img = Image.blend(img, nxt, a)
    return ImageChops.screen(img, _spores(t, w, h))


def loop_sec() -> float:
    return SCENE_SEC * max(1, len(scene_paths()))


def dirty_tiles(prev: Image.Image | None, cur: Image.Image, tile: int = 32) -> list:
    """Правоъгълниците, които трябва да се пратят: променените плочки, слети по редове.

    Черният фон не се мени, затова при Turing иначе бихме пращали 300 KB на кадър.
    """
    w, h = cur.size
    if prev is None or prev.size != cur.size:
        return [(0, 0, w, h)]
    diff = ImageChops.difference(prev, cur).convert("L").point(lambda v: 255 if v > 6 else 0)
    rects = []
    for y in range(0, h, tile):
        y2 = min(h, y + tile)
        run = None
        for x in range(0, w, tile):
            x2 = min(w, x + tile)
            if diff.crop((x, y, x2, y2)).getbbox():
                run = (run[0], y, x2, y2) if run else (x, y, x2, y2)
            elif run:
                rects.append(run)
                run = None
        if run:
            rects.append(run)
    return rects


def scene_frame(idx: int, t: float, w: int, h: int, period: float | None = None,
                breathe: bool = True):
    """Една сцена (без crossfade) — за GIF-а на SmallTV. None ако няма сцени."""
    paths = scene_paths()
    if not paths:
        return None
    base = _base(paths[idx % len(paths)], w, h)
    # без дишане: фиксиран zoom (както при ph=0), за да не се мени гъбата между кадрите
    img = _breathing(base, t if breathe else 0.0, w, h)
    return ImageChops.screen(img, _spores(t, w, h, period=period))


GIF_SEC = 6.0         # дължина на зациклания GIF
GIF_FPS = 5.0
GIF_COLORS = 63       # + 1 индекс за прозрачност в delta кадрите


def gif_bytes(idx: int, w: int = 240, h: int = 240, fps: float = GIF_FPS,
              colors: int = GIF_COLORS) -> bytes:
    """Сцена `idx` като зациклен GIF за SmallTV-то: гъбата стои, спорите се люшкат.

    SmallTV-то има ~3 MB flash, почти пълен с чужди картинки (на живо: 114 KB свободни),
    а upload, който не се побира, връща OK и записва празен файл. С дишане всеки кадър
    мени цялата гъба и GIF-ът е 300+ KB. Затова: неподвижна гъба, общ palette и delta
    кадри, в които непроменените пиксели са прозрачни -> 1-2 KB на кадър, ~50 KB общо.
    Дишането остава за Turing (там кадрите са по serial, без flash).
    """
    count = max(1, round(GIF_SEC * fps))
    rgb = []
    for k in range(count):  # t = k·GIF_SEC/count -> последният кадър прелива в първия
        f = scene_frame(idx, k * GIF_SEC / count, w, h, period=GIF_SEC, breathe=False)
        if f is None:
            return b""
        rgb.append(f)
    pal = rgb[0].quantize(colors=colors, method=Image.Quantize.MEDIANCUT,
                          dither=Image.Dither.NONE)
    clear = colors  # първият свободен индекс след palette-а
    frames = [pal]
    prev = pal.tobytes()
    for f in rgb[1:]:
        q = f.quantize(palette=pal, dither=Image.Dither.NONE)
        cur = q.tobytes()
        delta = bytes(clear if a == b else a for a, b in zip(cur, prev))
        d = Image.frombytes("P", q.size, delta)
        d.putpalette(pal.getpalette())
        frames.append(d)
        prev = cur
    buf = io.BytesIO()
    frames[0].save(buf, format="GIF", save_all=True, append_images=frames[1:],
                   duration=round(1000 * GIF_SEC / count), loop=0, optimize=False,
                   disposal=1, transparency=clear)
    return buf.getvalue()
