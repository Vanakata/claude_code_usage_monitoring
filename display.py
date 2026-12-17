#!/usr/bin/env python
"""Layout — рендерира Claude usage на Turing Rev A (480x320), /usage-style.

Източници:
  - usage_client.fetch_usage()  -> РЕАЛНИ 5h/weekly utilization % + reset (като /usage)
  - ccusage_client.fetch_snapshot() -> session cost/tokens на активния блок

Кадърът (фон, цветове, layout) идва целият от render.render_dashboard.
"""
from __future__ import annotations

import math
import os
import sys
import time
import types
from datetime import date
from functools import lru_cache

import serial
from PIL import Image, ImageChops, ImageDraw

try:
    sys.stdout.reconfigure(encoding="utf-8")
except (AttributeError, ValueError):
    pass

HERE = os.path.dirname(os.path.abspath(__file__))
LIB_DIR = os.path.join(HERE, "turing-smart-screen-python")
sys.path.insert(0, LIB_DIR)

from library.lcd.lcd_comm_rev_a import LcdCommRevA, Orientation, SubRevision  # noqa: E402

import ccusage_client as cc  # noqa: E402
import session_client as sc  # noqa: E402
import usage_client as uc  # noqa: E402
import profile_client as pc  # noqa: E402  — email/org (header overlay)
import screensaver as saver  # noqa: E402  — гъбите в screensaver фазата
import render as render_mod  # noqa: E402  — dashboard renderer (споделен; alias, че да не се сблъска с функцията render())

# rtscts: ако MCU-то задържи CTS, write без timeout блокира целия процес завинаги.
# Един запис е <=3840 B (ред от bitmap-а) — нормално ~50 ms; 5 s значи, че дисплеят виси.
SERIAL_WRITE_TIMEOUT = 5.0


def _safe_open_serial(self):
    """Замества библиотечния openSerial: RAISE вместо os._exit(0).

    Оригиналът прави os._exit(0) при липсващ/зает порт — НЕхванаемо, убива целия
    процес, и то с код 0 (успех) -> Task Scheduler не рестартира. Това е причината
    за "вечния бял екран" след дръпване. Тук хвърляме SerialException, за да я хване
    run.py и да reconnect-не (процесът остава жив завинаги).
    """
    port = self.com_port
    if port == "AUTO":
        port = self.auto_detect_com_port()
        if not port:
            raise serial.SerialException("AUTO: дисплеят не е намерен")
        self.com_port = port
    self.lcd_serial = serial.Serial(self.com_port, 115200, timeout=1, rtscts=True,
                                    write_timeout=SERIAL_WRITE_TIMEOUT)


# Patch-ваме на ниво клас -> покрива и __init__, и Reset(), и всеки retry.
LcdCommRevA.openSerial = _safe_open_serial

# --- Hardware (виж README) ---
# AUTO -> библиотеката намира устройството по VID/PID (USB35INCHIPSV2 / 1A86:5722),
# та преживява смяна на COM номера при ново включване. Override с env при нужда.
COM_PORT = os.environ.get("CLAUDE_USAGE_COM_PORT", "AUTO")
BRIGHTNESS = int(os.environ.get("CLAUDE_USAGE_BRIGHTNESS", "15"))
WIDTH, HEIGHT = 320, 480  # portrait dims; landscape -> 480x320 след SetOrientation

# Рендерът (dashboard тема, цветове, шрифтове) живее в render.py (споделен с SmallTV).

# Динамични региони — render_mod.BIG_DYN_REGIONS ги дава по mode (calm/5h/wk/ctx).
# Използваме ги за инкрементален redraw — пълен кадър само при mode-change,
# ден/тема/аларма/email/модел промени.

# Запас извън външния ръб на пръстена, който dirty rect маската още хваща. Върхът на
# pulse-а стига до r+0.15*th; с растеризацията на PIL 4 px изпускаха единични пиксели.
_MASK_PAD = 5


@lru_cache(maxsize=None)
def _ring_masks(geom, size=(480, 320)):
    """(анулус, център) — L маски 0/255 за пръстен geom=(cx, cy, r, th).

    Центърът е дискът вътре в stroke-а (числото), анулусът — останалото до r+_MASK_PAD.
    Двете покриват целия диск, без застъпване.
    """
    cx, cy, r, th = geom
    ctr = Image.new("L", size, 0)
    ri = r - th  # вътрешният ръб на stroke-а е r-th+1
    ImageDraw.Draw(ctr).ellipse([cx - ri, cy - ri, cx + ri, cy + ri], fill=255)
    ann = Image.new("L", size, 0)
    ro = r + _MASK_PAD
    ImageDraw.Draw(ann).ellipse([cx - ro, cy - ro, cx + ro, cy + ro], fill=255)
    return ImageChops.subtract(ann, ctr), ctr


def _area(box) -> int:
    return (box[2] - box[0]) * (box[3] - box[1])


def ring_dirty_rects(prev: Image.Image, cur: Image.Image, geoms) -> list:
    """Bbox-ове (x0, y0, x1, y1) на разликата prev→cur в пръстените `geoms`.

    За всеки пръстен — отделен bbox за анулуса (дъгата) и за центъра (числото): при
    sweep дъгата мърда в единия край, а числото е в средата, и общ bbox би пратил
    целия пръстен. Сливат се само ако обединението не е по-голямо от двете поотделно.
    """
    r, g, b = ImageChops.difference(prev, cur).split()
    diff = ImageChops.lighter(ImageChops.lighter(r, g), b)  # >0 където и да е канал
    out = []
    for geom in geoms:
        ann, ctr = _ring_masks(geom, prev.size)
        boxes = [bb for bb in (ImageChops.darker(diff, ann).getbbox(),
                               ImageChops.darker(diff, ctr).getbbox()) if bb]
        if len(boxes) == 2:
            a, c = boxes
            union = (min(a[0], c[0]), min(a[1], c[1]), max(a[2], c[2]), max(a[3], c[3]))
            if _area(union) <= _area(a) + _area(c):
                boxes = [union]
        out.extend(boxes)
    return out


def _push(lcd, frame: Image.Image, box) -> None:
    """Праща `box` от `frame` и го отразява в lcd._dash_frame (огледалото на екрана)."""
    tile = frame.crop(box)
    lcd.DisplayPILImage(tile, box[0], box[1])
    lcd._dash_frame.paste(tile, box[:2])


def push_ring_delta(lcd, frame: Image.Image, mode, keys) -> list:
    """Праща само промененото в пръстените `keys` спрямо последно изпратения кадър.

    Връща пратените box-ове. Иска lcd._dash_frame — render() го държи след всеки
    пълен кадър и инкрементален тик.
    """
    geoms = [render_mod.RING_GEOM[mode][k] for k in keys]
    boxes = ring_dirty_rects(lcd._dash_frame, frame, geoms)
    for box in boxes:
        _push(lcd, frame, box)
    return boxes


# --- Sweep: пръстенът „дотичва" от старата до новата стойност ---
SWEEP_STEPS = 6
SWEEP_STEP_SEC = 0.25
SWEEP_MIN_DELTA = 10.0  # % от пръстена; за CTX — 10% от LIMIT на сесията
# Пръстени със sweep по mode. Mini gauges (r=24) във focus mode-овете остават instant.
_SWEEP_KEYS = {None: ("5h", "wk", "ctx"), "5h": ("5h",), "wk": ("wk",), "ctx": ("ctx",)}


def _ring_pct(key: str, value, ctx_limit: int) -> float:
    return value / ctx_limit * 100 if key == "ctx" else value


def _plan_sweeps(prev_mode, mode, need_full: bool, shown: dict, prev_sid,
                 real: dict, sid, ctx_limit: int) -> dict:
    """{ключ: (от, до)} — кои пръстени да „дотичат" този тик. Празен = instant.

    - влизане във focus 5h/wk: големият пръстен тръгва от 0;
    - влизане в ctx focus: CTX тръгва от показаното досега (calm пръстен или mini);
    - иначе, без пълен кадър: скок >= SWEEP_MIN_DELTA от показаното (и надолу).
    CTX анимира само в същата сесия: друг session_id е друг контекст, не движение.
    Пълен кадър извън влизане във focus (ден/тема/аларма/email/модел/събуждане) е instant.
    """
    plan = {}
    entered = prev_mode != mode
    for key in _SWEEP_KEYS[mode]:
        to = real[key]
        if to is None:
            continue
        old = shown.get(key)
        same_session = key != "ctx" or (sid is not None and sid == prev_sid)
        if entered and key == mode and mode in ("5h", "wk"):
            frm = 0.0
        elif entered and key == "ctx" and mode == "ctx":
            if old is None or not same_session:
                continue
            frm = old
        elif need_full or old is None or not same_session:
            continue
        elif abs(_ring_pct(key, to, ctx_limit) - _ring_pct(key, old, ctx_limit)) < SWEEP_MIN_DELTA:
            continue
        else:
            frm = old
        if frm != to:
            plan[key] = (frm, to)
    return plan


def _ease_out_quad(t: float) -> float:
    return 1 - (1 - t) ** 2


def _sweep(lcd, frame_at, mode, plan: dict) -> None:
    """SWEEP_STEPS кадъра през SWEEP_STEP_SEC; праща само dirty rect-овете на пръстените.

    Блокира тика ~1.5 s — синхронно, serial-ът не е thread-safe. Последната стъпка е
    точно целевата стойност, така че огледалото завършва равно на реалния кадър.
    """
    t0 = time.monotonic()
    for i in range(1, SWEEP_STEPS + 1):
        if getattr(lcd, "_needs_reinit", False):
            return  # serial reopen (в тика или в предна стъпка) — run.py прави reconnect
        e = _ease_out_quad(i / SWEEP_STEPS)
        override = {}
        for key, (frm, to) in plan.items():
            v = to if i == SWEEP_STEPS else frm + (to - frm) * e
            override[key] = int(round(v)) if key == "ctx" else v
        delay = t0 + i * SWEEP_STEP_SEC - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        if render_mod.theme_for_now() != lcd._dash_theme:
            return  # темата се обърна насред sweep-а — следващият тик прави пълен кадър
        push_ring_delta(lcd, frame_at(override), mode, plan)


def _resilient_write_line(self, line: bytes) -> None:
    """WriteLine с reopen+resend (като оригинала) НО маркира за пълен re-init.

    Защо: при serial срив оригиналът reopen-ва насред bitmap и продължава ->
    кадърът се ДОВЪРШВА (иначе остава бял/недорисуван), но е разместен. Затова
    вдигаме `_needs_reinit` -> run.py прави чист пълен reconnect веднага след кадъра
    (HELLO-resync + Clear + orientation) -> следващият кадър е чист.
    Ако устройството наистина го няма, openSerial/resend ще гръмнат -> грешката
    изхвърча -> run.py пак прави reconnect.
    Write timeout (SERIAL_WRITE_TIMEOUT) изхвърча веднага, без reopen: редът е
    недописан, протоколът е разместен, а reopen+resend към висящ дисплей пак би чакал.
    """
    try:
        self.serial_write(line)
    except serial.SerialTimeoutException:
        raise
    except serial.SerialException:
        self._needs_reinit = True
        self.closeSerial()
        time.sleep(1)
        self.openSerial()       # ако портът го няма -> raise -> run.py reconnect
        self.serial_write(line)  # ако и това гръмне -> raise -> run.py reconnect


def connect(port: str = COM_PORT) -> LcdCommRevA:
    print(f"[display] Свързвам Rev A на {port}...")
    lcd = LcdCommRevA(com_port=port, display_width=WIDTH, display_height=HEIGHT)
    lcd._needs_reinit = False
    # reopen+resend, но с маркер за чист re-init след кадъра (виж _resilient_write_line)
    lcd.WriteLine = types.MethodType(_resilient_write_line, lcd)
    lcd.Reset()
    # След replug дисплеят cold-boot-ва: CH340 мостът е готов преди screen MCU-то.
    # Retry-ваме HELLO докато не върне ВАЛИДЕН отговор — това едновременно изчаква
    # boot-а И гарантира byte-alignment на протокола (иначе HELLO се чете разместен
    # -> всички следващи команди са офсетнати -> размазан кадър в portrait).
    for attempt in range(10):
        try:
            lcd.lcd_serial.reset_input_buffer()
            lcd.lcd_serial.reset_output_buffer()
        except Exception:
            pass
        try:
            lcd.InitializeComm()  # _hello -> сетва lcd.sub_revision
        except serial.SerialException:
            pass  # още буутва -> retry
        if getattr(lcd, "sub_revision", None) == SubRevision.USBMONITOR_3_5:
            break
        print(f"[display] HELLO не е синхронизиран (опит {attempt + 1}/10) — изчаквам boot...")
        time.sleep(2)
    lcd.SetBrightness(level=BRIGHTNESS)
    lcd.Clear()  # вътрешно връща PORTRAIT
    lcd.SetOrientation(orientation=Orientation.REVERSE_LANDSCAPE)  # 480x320, обърнато 180°
    lcd._dash_base = False  # render() ще нарисува пълния кадър при първото извикване
    lcd._dash_day = None
    lcd._dash_mode = None   # focus mode state (None=calm | "5h" | "wk" | "ctx")
    lcd._dash_frame = None  # огледало на екрана — база за dirty rects (push_ring_delta)
    lcd._dash_shown = {}    # показаните стойности на пръстените (база за sweep)
    lcd._dash_sid = None    # session_id на показания CTX
    lcd._pulse_on = False   # върхът на CTX дъгата пулсира (animate() между тиковете)
    lcd._pulse_phase = 0
    lcd._wait_frame = None  # огледало на екрана с чакащите (None = не е на екрана)
    return lcd


def render(lcd: LcdCommRevA, usage, snap, session=None) -> None:
    """Dashboard рендер (480x320), инкрементален -> без насичане.

    Пълен кадър се рисува при connect, смяна на ден/тема/аларма/акаунт/модел и
    **смяна на focus mode** (calm↔5h/wk/ctx). Иначе — само динамичните региони за
    активния mode (render_mod.BIG_DYN_REGIONS[mode]). След кадъра пръстен, който
    е скочил (виж _plan_sweeps), „дотичва" до новата стойност (_sweep). Pulse-ът
    на върха на CTX дъгата се решава тук, а фазите му между тиковете рисува animate().
    """
    profile = pc.get_profile()
    lcd._wait_frame = None  # екранът с чакащите вече не е там -> следващият е пълен кадър
    prev_mode = getattr(lcd, "_dash_mode", None)
    mode = render_mod.pick_focus_mode(usage, session, prev_mode)
    today = date.today()
    theme = render_mod.theme_for_now()  # смяна на тема (ден/нощ) -> пълен redraw
    alarm_now = bool(render_mod.alarm_breaches(usage))  # аларма -> рамка/червен header
    # редът на акаунта е в header-а (статичен регион) -> смяна на акаунта ИЛИ на
    # статуса на числата (червено "!" / кехлибарено "?") иска пълен redraw
    account = pc.numbers_status(usage)
    acct = render_mod.account_line(profile, account)
    # етикетът на модела също е в статичния header
    models = snap.block.models if snap and snap.block else []
    model = render_mod.model_label(models)
    # connect или събуждане от screensaver -> показаното досега не важи (няма sweep)
    fresh = not getattr(lcd, "_dash_base", False)
    real = render_mod.ring_values(usage, session)
    sid = session.session_id if session else None
    need_full = (fresh
                 or getattr(lcd, "_dash_day", None) != today
                 or getattr(lcd, "_dash_theme", "init") != theme
                 or alarm_now or getattr(lcd, "_dash_alarm", False) != alarm_now
                 or getattr(lcd, "_dash_email", "init") != acct
                 # snap=None (ccusage timeout) не е смяна на модела — иначе всеки
                 # timeout и възстановяване биха дали по два пълни кадъра
                 or (snap is not None and getattr(lcd, "_dash_model", "init") != model)
                 or prev_mode != mode)
    shown = {} if fresh else getattr(lcd, "_dash_shown", {})
    prev_sid = None if fresh else getattr(lcd, "_dash_sid", None)
    limit = sc.ctx_limit(session)
    plan = _plan_sweeps(prev_mode, mode, need_full, shown, prev_sid, real, sid, limit)
    pulse = _pulse_wanted(shown.get("ctx"), prev_sid, real["ctx"], sid, limit)
    # пулсът продължава от фазата, на която е, за да не мигне върхът на тика
    if pulse and not getattr(lcd, "_pulse_on", False):
        lcd._pulse_phase = 0
    tip = _pulse_glow(lcd._pulse_phase) if pulse else None

    def frame_at(ring_override=None, ctx_tip=tip):
        return render_mod.render_dashboard(usage, snap, 480, 320, profile=profile,
                                           session=session, mode=mode,
                                           ring_override=ring_override, ctx_tip=ctx_tip,
                                           account=account)

    # кадърът на тика държи анимираните пръстени на началната стойност на sweep-а
    frame = frame_at({k: frm for k, (frm, _) in plan.items()})
    if need_full:
        lcd.DisplayPILImage(frame, 0, 0)   # пълен кадър
        lcd._dash_frame = frame
        lcd._dash_base = True
        lcd._dash_day = today
        lcd._dash_theme = theme
        lcd._dash_alarm = alarm_now
        lcd._dash_email = acct
        lcd._dash_model = model
        lcd._dash_mode = mode
    else:
        for box in render_mod.BIG_DYN_REGIONS.get(mode, []):
            _push(lcd, frame, box)
    if plan:
        print("[display] sweep " + ", ".join(
            f"{k} {_fmt_ring(k, a)}→{_fmt_ring(k, b)}" for k, (a, b) in plan.items()))
        _sweep(lcd, frame_at, mode, plan)
    lcd._dash_shown = real
    lcd._dash_sid = sid
    lcd._pulse_on = pulse
    lcd._pulse_frame_at = frame_at
    lcd._pulse_due = time.monotonic() + PULSE_PHASE_SEC


def render_waiting(lcd: LcdCommRevA, waiting, usage) -> None:
    """Екранът с чакащите сесии (render_mod.render_waiting). Влизане -> пълен кадър,
    после само променените 32px плочки (възрастта мърда всяка минута, редът — при
    смяна на списъка). Бюджетът след това е пълен кадър: `_dash_mode` е замразен, така
    че ако focus режимът се е сменил междувременно, връщането е влизане във focus (sweep)."""
    frame = render_mod.render_waiting(waiting, 480, 320, usage=usage)
    for box in saver.dirty_tiles(getattr(lcd, "_wait_frame", None), frame):
        lcd.DisplayPILImage(frame.crop(box), box[0], box[1])
    lcd._wait_frame = frame
    lcd._dash_base = False  # връщане към бюджета -> пълен кадър, показаното не важи
    lcd._pulse_on = False   # animate() иначе рисува върха на CTX дъгата върху списъка


def _fmt_ring(key: str, value) -> str:
    return f"{value // 1000}K" if key == "ctx" else f"{value:.0f}%"


# --- Pulse: върхът на CTX дъгата свети, докато контекстът расте над WARN (или над
# LIMIT, ако моделът на сесията компактира преди WARN) ---
PULSE_PHASES = 6
PULSE_PHASE_SEC = 0.24  # 6 x 0.24 s ≈ 0.7 Hz


def _pulse_wanted(prev_tok, prev_sid, tok, sid, ctx_limit: int) -> bool:
    return (tok is not None and prev_tok is not None and tok >= min(sc.CTX_WARN, ctx_limit)
            and sid is not None and sid == prev_sid and tok > prev_tok)


def _pulse_glow(phase: int) -> float:
    return 0.5 + 0.5 * math.cos(2 * math.pi * (phase % PULSE_PHASES) / PULSE_PHASES)


def animate(lcd) -> float | None:
    """Следващата фаза на pulse-а между тиковете (run._idle_until я вика).

    Праща само dirty rect-а на върха (~1 KB). Връща след колко секунди да се
    извика пак, или None — няма какво да се анимира до следващия тик. При смяна на
    темата чака тика (той прави пълен кадър), за да не излезе пръстен в другата тема.
    """
    if not getattr(lcd, "_pulse_on", False):
        return None
    if render_mod.theme_for_now() != getattr(lcd, "_dash_theme", None):
        return None
    now = time.monotonic()
    if now < lcd._pulse_due:
        return lcd._pulse_due - now
    lcd._pulse_phase = (lcd._pulse_phase + 1) % PULSE_PHASES
    frame = lcd._pulse_frame_at(ctx_tip=_pulse_glow(lcd._pulse_phase))
    push_ring_delta(lcd, frame, lcd._dash_mode, ["ctx"])
    # закъснели ли сме (SmallTV push в `both`, бавен serial) — без поредица наваксващи кадри
    lcd._pulse_due = max(lcd._pulse_due + PULSE_PHASE_SEC, now + PULSE_PHASE_SEC / 2)
    return max(0.0, lcd._pulse_due - time.monotonic())


# Screensaver анимацията (гъбите): кадър на SAVER_FRAME_SEC между тиковете, само
# променените плочки — черният фон стои, затова кадърът е ~1/3 от екрана.
SAVER_FRAME_SEC = 0.2


def saver_start(lcd) -> None:
    lcd._saver_on = True
    lcd._wait_frame = None  # гъбите рисуват върху екрана с чакащите
    lcd._saver_t0 = time.monotonic()
    lcd._saver_due = lcd._saver_t0  # първият кадър веднага, следващите през SAVER_FRAME_SEC
    lcd._saver_prev = None  # първият кадър е пълен


def saver_stop(lcd) -> None:
    lcd._saver_on = False
    lcd._saver_prev = None
    lcd._dash_base = False  # dashboard-ът се рисува наново при следващия render()


def saver_step(lcd) -> float | None:
    """Следващият кадър на screensaver-а (run._idle_until го вика като animate()).

    Връща след колко секунди да се извика пак, None ако screensaver-ът не върви.
    Закъснее ли кадърът (бавен serial), не наваксваме — просто следващият е по-късно.
    """
    if not getattr(lcd, "_saver_on", False):
        return None
    now = time.monotonic()
    if now < lcd._saver_due:
        return lcd._saver_due - now
    img = saver.frame(now - lcd._saver_t0, 480, 320)
    if img is None:  # сцените изчезнаха — run.py ще мине на ScreenOff на следващия тик
        return None
    for box in saver.dirty_tiles(lcd._saver_prev, img):
        lcd.DisplayPILImage(img.crop(box), box[0], box[1])
    lcd._saver_prev = img
    lcd._saver_due = max(lcd._saver_due + SAVER_FRAME_SEC, now + SAVER_FRAME_SEC / 2)
    return max(0.0, lcd._saver_due - time.monotonic())


def render_once() -> int:
    try:
        usage = uc.fetch_usage()
    except uc.UsageError as exc:
        print(f"[display] usage ГРЕШКА: {exc}", file=sys.stderr)
        return 1

    # ccusage е best-effort — gauge-овете и без него работят
    snap = None
    try:
        snap = cc.fetch_snapshot()
    except cc.CcusageError as exc:
        print(f"[display] ccusage недостъпен ({exc}) — session ще е празен", file=sys.stderr)

    lcd = connect()
    render(lcd, usage, snap)
    lcd.closeSerial()
    print("[display] Кадър изрисуван — провери дисплея.")
    return 0


if __name__ == "__main__":
    sys.exit(render_once())
