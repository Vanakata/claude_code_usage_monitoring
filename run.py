#!/usr/bin/env python
"""Refresh loop — обновява дисплея(ите) на интервал.

CLAUDE_USAGE_TARGET: turing | smalltv | both (default turing).
В `both` режим ЕДИН процес дърпа /usage веднъж и рисува на двата дисплея —
така не удвояваме виканиятa към endpoint-а (по-малко 429).

Цикъл: fetch (реален /usage + ccusage) -> render към всеки backend -> sleep.
Всеки backend има НЕЗАВИСИМ error handling — ако единият падне, другият продължава.

ВАЖНО: Turing backend-ът убива protected TURMO.exe -> пусни процеса **elevated**
(autostart task с highest privileges). SmallTV (HTTP) не иска elevation. Виж README.
"""
import faulthandler
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime, timezone

try:
    # line-buffered + utf-8 -> логовете излизат веднага (важно за autostart лога)
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
except (AttributeError, ValueError):
    pass


class _Stamped:
    """Wrapper на stdout/stderr: слага `YYYY-MM-DD HH:MM:SS` в началото на всеки ред.

    Без timestamps run.log не казва КОГА е дошъл 429/403 — диагнозата на
    висящ екран ставаше на гадаене. Обвиваме потока (не print-овете), за да
    хванем и редовете от display_*.py, и traceback-овете.
    """

    def __init__(self, stream):
        self._s = stream
        self._bol = True  # следващият write е в началото на ред

    def write(self, text):
        out = []
        for part in text.splitlines(keepends=True):
            if self._bol:
                out.append(datetime.now().strftime("%Y-%m-%d %H:%M:%S "))
            out.append(part)
            self._bol = part.endswith("\n")
        return self._s.write("".join(out))

    def __getattr__(self, name):  # flush, encoding, fileno, ... -> оригинала
        return getattr(self._s, name)


sys.stdout = _Stamped(sys.stdout)
sys.stderr = _Stamped(sys.stderr)

import serial  # noqa: E402
from serial.tools.list_ports import comports  # noqa: E402

import ccusage_client as cc  # noqa: E402
import profile_client as pc  # noqa: E402
import screensaver as saver  # noqa: E402
import session_client as sc  # noqa: E402
import usage_client as uc  # noqa: E402
import waiting_client as wc  # noqa: E402

INTERVAL = int(os.environ.get("CLAUDE_USAGE_INTERVAL", "15"))
# `/usage` е реверс-инженерен API — кешираме отговора за да не тропаме често (429 риск).
# Loop-ът извиква fetch_usage() само ако прошло > API_INTERVAL от последния успех.
API_INTERVAL = int(os.environ.get("CLAUDE_USAGE_API_INTERVAL", "60"))
SETTLE_SECONDS = int(os.environ.get("CLAUDE_USAGE_SETTLE", "4"))  # MCU boot след replug
# Screensaver (Turing + SmallTV, едно и също правило): screen off след IDLE_MIN минути
# без активност в НИТО ЕДНА Claude Code сесия (CLI или Desktop — sc.last_activity).
# Преди беше нощ 22-07 + ccusage активен блок: гасеше докато още работиш вечер, а
# ccusage гърми на някои машини и тогава второто правило изобщо не хващаше.
IDLE_MIN = int(os.environ.get("CLAUDE_USAGE_IDLE_MIN", "30"))
# Между будно и черно: SAVER_MIN минути screensaver анимация (гъбите, screensaver.py).
# 0 или празна assets/screensaver/ -> направо черно, както преди.
SAVER_MIN = int(os.environ.get("CLAUDE_USAGE_SAVER_MIN", "30"))
# Жив, но висящ процес е най-лошият случай: write_timeout помага само ако драйверът
# спазва COMMTIMEOUTS (иначе pyserial чака IRP-то вечно), а task-ът е IgnoreNew и не го
# подменя -> екранът замръзва за часове. Итерация над WATCHDOG_SEC -> stack в run.log +
# exit 1, а 10-минутният trigger на task-а вдига нов процес. Итерацията включва INTERVAL
# сън (animate() пише по serial-а и там), затова бюджетът е над него. Реалистичният
# най-лош тик е 2-4 мин; сумата на всички retry-и минава 10 мин, но иска serial, 401 и
# мрежа да куцат едновременно, а цената на фалшив fire е само рестарт.
WATCHDOG_SEC = INTERVAL + 600


AWAKE, SAVER, OFF = "awake", "saver", "off"


def _screen_phase(now: datetime) -> str:
    """AWAKE до IDLE_MIN без сесийна активност, после SAVER (анимация) за SAVER_MIN, после OFF.

    `now` е aware (UTC). При IO грешка не гадаем: оставяме дисплея буден.
    """
    try:
        last = sc.last_activity()
    except Exception as exc:
        print(f"[run] screensaver: last_activity недостъпен: {exc!r}", file=sys.stderr)
        return AWAKE
    if last is None:
        return OFF  # няма нито една сесия -> няма какво да гледаш
    idle = (now - last).total_seconds()
    if idle <= IDLE_MIN * 60:
        return AWAKE
    if idle <= (IDLE_MIN + SAVER_MIN) * 60 and saver.available():
        return SAVER
    return OFF


def kill_turmo() -> None:
    """Убива Turing vendor app-а, ако държи COM5 (иска elevation за protected процес)."""
    try:
        r = subprocess.run(["taskkill", "/F", "/IM", "TURMO.exe"],
                           capture_output=True, text=True)
        if r.returncode == 0:
            print("[run] TURMO.exe killed")
        elif "not found" not in (r.stderr + r.stdout).lower() and "168" not in r.stderr:
            print(f"[run] TURMO kill не успя (elevated ли си?): {r.stderr.strip()[:120]}",
                  file=sys.stderr)
    except FileNotFoundError:
        pass  # не-Windows / няма taskkill


def _resolve_port():
    """Намира COM порта на дисплея по VID/PID/serial. None ако е изключен.

    Преглед ПРЕДИ да конструираме LCD-то — иначе библиотечният openSerial прави
    os._exit(0) (твърд kill, нехванаем) когато портът липсва/е зает.
    """
    override = os.environ.get("CLAUDE_USAGE_COM_PORT")
    if override and override != "AUTO":
        return override
    for p in comports():
        if p.serial_number == "USB35INCHIPSV2" or (p.vid == 0x1A86 and p.pid == 0x5722):
            return p.device
    return None


def _ensure_free(port: str) -> bool:
    """Проверява че портът се отваря (свободен е). При зает -> убива TURMO и пробва пак."""
    for attempt in range(2):
        try:
            serial.Serial(port, 115200, timeout=1, rtscts=True).close()
            return True
        except serial.SerialException as exc:
            if attempt == 0 and any(s in str(exc) for s in ("Access is denied", "PermissionError", "denied")):
                print(f"[run] {port} зает — убивам TURMO и пробвам пак", file=sys.stderr)
                kill_turmo()
                time.sleep(1)
                continue
            print(f"[run] {port} не се отваря: {exc}", file=sys.stderr)
            return False
    return False


def _snapshot():
    """ccusage session данни (best-effort)."""
    try:
        return cc.fetch_snapshot()
    except cc.CcusageError as exc:
        print(f"[run] ccusage недостъпен: {exc}", file=sys.stderr)
        return None


_SESSION_COSTS = cc.SessionCostCache()


def _attach_session_cost(snap, session) -> None:
    """Цената на показаната сесия (SES) към snapshot-а (best-effort). Без snapshot
    (ccusage недостъпен) рендерът показва „—" за всички суми, SES също."""
    if snap is None or session is None:
        return
    try:
        snap.session_cost = _SESSION_COSTS.get(session.session_id,
                                               sc.transcripts_mtime(session))
    except cc.CcusageError as exc:
        print(f"[run] ccusage session недостъпен: {exc}", file=sys.stderr)


def _session():
    """Context tokens на най-скорошно активната Claude Code сесия (best-effort, fail-soft)."""
    try:
        return sc.fetch()
    except Exception as exc:  # jsonl parsing / IO — never take down the loop
        print(f"[run] session недостъпен: {exc}", file=sys.stderr)
        return None


class _WaitingFeed:
    """Чакащите сесии от devBook, веднъж на тик. devBook върви, когато го пуснеш: спрян
    или счупен -> [] и екранът е бюджетът. В лога е само смяната отговаря ↔ не отговаря,
    иначе спрян devBook би бил ред на всеки 15 s."""

    def __init__(self):
        self.up = None  # None = още не е питан

    def read(self) -> list:
        try:
            waiting = wc.fetch()
        except wc.DevBookError as exc:
            if self.up is not False:
                print(f"[run] devBook: {exc} — само бюджетът", file=sys.stderr)
            self.up = False
            return []
        except Exception:  # бъг в parse-а не бива да сваля бюджета (като _session)
            print("[run] devBook отговорът не се чете — само бюджетът", file=sys.stderr)
            traceback.print_exc()
            return []
        if self.up is not True:
            print(f"[run] devBook отговаря ({wc.DEVBOOK_URL}) — чакащите сесии са от него")
        self.up = True
        return waiting


class TuringDriver:
    """Serial Turing дисплей: preflight + connect + reconnect + TURMO kill."""

    shows_session_cost = True
    shows_waiting = True

    def __init__(self):
        import display as d
        self.d = d
        self.lcd = None
        # False само когато tick-ът не е намерил дисплея (няма порт / зает). Drop при
        # serial/render грешка (и в animate()) не е отсъствие: следващият tick го вдига
        # и рисува числата, т.е. fetch-ът трябва да продължи. До първия tick — тук е.
        self.present = True
        kill_turmo()  # разчисти порта при старт

    def tick(self, usage, snap, session, waiting=()) -> None:
        """`waiting` — чакащите сесии от devBook (waiting_client, подредени). Докато има
        поне една, целият екран е тях и екранът е буден, и от гъбите, и от черното.
        Бюджетът се връща на първия тик без чакаща, а сънят е пак по _screen_phase."""
        for _ in range(4):  # позволи няколко чисти reconnect-а в рамките на тика
            try:
                if self.lcd is None:
                    port = _resolve_port()
                    if port is None:
                        self.present = False
                        print("[run] turing: дисплеят не е намерен — пропускам", file=sys.stderr)
                        return
                    if not _ensure_free(port):
                        self.present = False
                        return
                    time.sleep(SETTLE_SECONDS)  # MCU boot след replug
                    self.lcd = self.d.connect(port)
                self.present = True
                # screensaver: пропускаме render когато screen е off (спестява serial трафик
                # и запазва MCU-то от излишни bitmap-и до чер екран). В SAVER фазата
                # кадрите идват от animate() -> d.saver_step между тиковете.
                # Чакаща сесия буди екрана: тя не пише в транскрипта, докато чака,
                # и last_activity би го приспала насред чакането.
                phase = AWAKE if waiting else _screen_phase(datetime.now(timezone.utc))
                saver_on = getattr(self.lcd, "_saver_on", False)
                if phase == OFF:
                    if saver_on:
                        self.d.saver_stop(self.lcd)
                    if not getattr(self.lcd, "_screen_off", False):
                        self.lcd.ScreenOff()
                        self.lcd._screen_off = True
                        print("[run] turing: screensaver ON (черно)")
                    return
                if phase == SAVER:
                    if getattr(self.lcd, "_screen_off", False):
                        self.lcd.ScreenOn()
                        self.lcd._screen_off = False
                    if not saver_on:
                        self.d.saver_start(self.lcd)
                        print("[run] turing: screensaver ON (анимация)")
                    return
                if saver_on:
                    self.d.saver_stop(self.lcd)
                    print("[run] turing: screensaver OFF")
                if getattr(self.lcd, "_screen_off", False):
                    self.lcd.ScreenOn()
                    self.lcd._screen_off = False
                    self.lcd._dash_base = False  # force full redraw при събуждане
                    self.lcd._wait_frame = None
                    print("[run] turing: screensaver OFF")
                if waiting:
                    self.d.render_waiting(self.lcd, waiting, usage)
                else:
                    self.d.render(self.lcd, usage, snap, session)
                if getattr(self.lcd, "_needs_reinit", False):
                    self._drop()
                    print("[run] turing: serial reopen — чист reconnect", file=sys.stderr)
                    continue  # чист reconnect веднага, в същия тик
                print(_waiting_line("turing", waiting) if waiting
                      else _status_line("turing", usage, session, snap))
                return
            except Exception as exc:  # serial/render -> reconnect следващия тик
                msg = str(exc)
                print(f"[run] turing грешка: {type(exc).__name__}: {msg[:140]}", file=sys.stderr)
                self._drop()
                if any(s in msg for s in ("Access is denied", "PermissionError", "could not open")):
                    kill_turmo()
                return

    def animate(self):
        """Фаза на pulse-а (или кадър на screensaver-а) между тиковете. Секунди до
        следващата или None (няма какво)."""
        if self.lcd is None or getattr(self.lcd, "_screen_off", False):
            return None
        try:
            if getattr(self.lcd, "_saver_on", False):
                wait = self.d.saver_step(self.lcd)
            else:
                wait = self.d.animate(self.lcd)
        except Exception as exc:  # serial -> reconnect на следващия тик
            print(f"[run] turing грешка (анимация): {type(exc).__name__}: {str(exc)[:140]}",
                  file=sys.stderr)
            # бъг в рендера на pulse-а иначе изглежда като serial срив всеки интервал
            traceback.print_exc()
            self._drop()
            return None
        if getattr(self.lcd, "_needs_reinit", False):
            self._drop()
            print("[run] turing: serial reopen при анимация — reconnect на следващия тик",
                  file=sys.stderr)
            return None
        return wait

    def _drop(self):
        try:
            if self.lcd:
                self.lcd.closeSerial()
        except Exception:
            pass
        self.lcd = None


class SmallTvDriver:
    """SmallTV HTTP дисплей (WiFi). Без serial/TURMO/elevation.

    Собствен sub-interval: flash е малък и има write cycles → push максимум веднъж
    на CLAUDE_USAGE_SMALLTV_INTERVAL сек. (default 60). Loop-ът може да ти тика
    на 15s без да убиеш flash-а.
    """

    shows_session_cost = False  # без суми по дизайн → без `ccusage session` (~2.5 s)
    shows_waiting = False       # чакащите са само на Turing: devBook не върви при SmallTV-то

    def __init__(self):
        import display_smalltv as backend
        self.backend = backend
        self.handle = None
        self.push_interval = int(os.environ.get("CLAUDE_USAGE_SMALLTV_INTERVAL", "60"))
        self.last_push_at = 0.0
        self.phase = AWAKE   # какво показва дисплеят в момента
        self.saver_idx = 0   # коя сцена е GIF-ът — редуват се при всяко заспиване
        self.present = True  # като при Turing: False само когато connect() не стига до него

    def animate(self):
        return None  # SmallTV не се анимира (flash, JPEG push)

    def tick(self, usage, snap, session, waiting=()) -> None:  # waiting: само Turing
        now = time.monotonic()
        phase = _screen_phase(datetime.now(timezone.utc))
        # смяна на фазата минава веднага, а не до 60s по-късно. В SAVER/OFF няма какво
        # да се праща повторно: GIF-ът се върти от ESP-то, черното си стои.
        if self.handle is not None and phase == self.phase and (
                phase != AWAKE or (now - self.last_push_at) < self.push_interval):
            return  # cooldown — щади flash-а
        try:
            if self.handle is None:
                try:
                    self.handle = self.backend.connect()  # cleanup + theme=3 + autoplay off + brt
                except self.backend.SmallTvError:
                    self.present = False
                    raise
                self.phase = AWAKE  # connect() връща нормалната яркост
            self.present = True
            # screensaver — същото правило като Turing (_screen_phase)
            if phase == OFF:
                if self.phase != OFF:
                    self.backend.screen_off(self.handle)
                    self.phase = OFF
                    print("[run] smalltv: screensaver ON (черно)")
                return
            if phase == SAVER:
                if self.phase != SAVER:
                    ok = self.backend.screen_saver(self.handle, self.saver_idx)
                    self.saver_idx += 1
                    self.phase = SAVER  # и при неуспех: черно до края на фазата, без retry
                    print("[run] smalltv: screensaver ON (" + ("анимация" if ok else "черно") + ")")
                return
            if self.phase != AWAKE:
                self.backend.screen_on(self.handle)
                self.phase = AWAKE
                print("[run] smalltv: screensaver OFF")
            self.backend.render(self.handle, usage, snap, session)
            self.last_push_at = now
            print(_status_line("smalltv", usage, session, snap))
        except self.backend.SmallTvError as exc:
            print(f"[run] smalltv мрежова грешка (reconnect): {exc}", file=sys.stderr)
            self.handle = None
        except Exception as exc:
            print(f"[run] smalltv грешка: {type(exc).__name__}: {str(exc)[:140]}", file=sys.stderr)
            self.handle = None


def _status_line(name, usage, session, snap) -> str:
    """Общ лог ред за всеки driver — един и същ формат за Turing и SmallTV.

    `ses` е във формата на лентата на session-cost плъгина (tokens · $), за сверка.
    """
    if not usage:
        return f"[run] {name}: кадър без usage данни (--)"
    ctx_s = f" ctx {session.tokens // 1000}K" if session else ""
    cost = snap.session_cost if snap else None
    ses_s = (f" ses {cc.format_tokens(cost.total_tokens)} · "
             f"{cc._ge(snap.session_unpriced)}${cost.cost_usd:.2f}" if cost else "")
    return (f"[run] {name}: 5h {usage.five_hour.utilization:.0f}% "
            f"wk {usage.seven_day.utilization:.0f}%{ctx_s}{ses_s}")


def _waiting_line(name, waiting) -> str:
    """Лог редът, докато екранът е на чакащите: колко и коя е първата (тя е клавишът)."""
    first = waiting[0]
    return f"[run] {name}: чакат {len(waiting)} — първата {first.project} ({first.kind})"


def _stale(u) -> bool:
    """True когато in-memory кешът е надживял CACHE_MAX_AGE.

    load_cache() пази това правило само при старт. Без проверка и в loop-а един
    дълъг fail (излязъл си от Claude, счупен endpoint) държи ПОСЛЕДНИТЕ добри
    проценти на екрана с дни — изглежда като зациклил дисплей и подвежда.
    По-добре '--'.
    """
    if u is None:
        return False
    age = (datetime.now(timezone.utc) - u.generated_at).total_seconds()
    return age > uc.CACHE_MAX_AGE


def _shows_usage(drivers) -> bool:
    """Друга машина с monitor на същия CLI login дърпа същия акаунт, а /usage 429-ва
    (14.12 — с Retry-After до час): машина с изключен/недостъпен дисплей или черен екран
    (никой не работи на нея) не бива да изпразва лимита на тази, на която работиш.
    Чакаща сесия буди Turing-а и от screensaver-а, но gate-а не отваря: одобрение няма
    таван, а оставено вечерта би дърпало цяла нощ. Алармата там е от кеша (Иван, 14.12).
    Без дисплей фазата не се смята — тя сканира транскриптите.
    """
    return (any(drv.present for drv in drivers)
            and _screen_phase(datetime.now(timezone.utc)) == AWAKE)


def _idle_until(deadline: float, drivers) -> None:
    """Чака до deadline-а (monotonic), като между тиковете дава на driver-ите да
    анимират (pulse на Turing). Синхронно, без threads — serial-ът не е thread-safe.
    """
    while time.monotonic() < deadline:
        waits = [w for w in (drv.animate() for drv in drivers) if w is not None]
        time.sleep(max(0.0, min([deadline - time.monotonic()] + waits)))


def _loop(drivers) -> int:
    # кеш — на usage грешка (429/мрежа) рисуваме последното добро; при старт се
    # зарежда от диска, за да не виси '--' докато 429-ките отшумят след рестарт
    last_usage = uc.load_cache(pc.active_account()[0])
    if last_usage:
        age = datetime.now(timezone.utc) - last_usage.generated_at
        print(f"[run] usage от disk кеша ({uc._fmt_delta(age)} стар)")
    # Fetch-ът върви по СОБСТВЕН такт (API_INTERVAL), не по INTERVAL — рендерът е
    # на 15s, но /usage не понася 240 заявки/час: дърпаше на всеки тик и endpoint-ът
    # 429-ваше вечно, кешът изтичаше (12h) и екранът висеше на '--'.
    # Cap-ът е 30x API_INTERVAL (~30 мин): endpoint-ът остава rate-limited с часове,
    # ако веднъж си го спамил, и чукането на 5 мин само държи bucket-а празен.
    # Кешът покрива дупката, а 12h правилото пази от замразени числа за дни.
    penalty = 0  # 429 backoff множител: 1, 2, 4, 8, 16 → cap 30
    next_fetch = 0.0  # monotonic deadline; 0 = дърпай веднага при старт
    logged_shows = None
    # devBook само ако някой дисплей показва чакащите (SmallTV машината не го пита)
    feed = _WaitingFeed() if any(drv.shows_waiting for drv in drivers) else None
    try:
        while True:
            # всяко викане отменя предното -> броим само текущата итерация
            faulthandler.dump_traceback_later(WATCHDOG_SEC, exit=True)
            now_m = time.monotonic()
            fresh = False
            shows = _shows_usage(drivers)
            if shows != logged_shows:
                logged_shows = shows
                print("[run] usage: " + ("дърпам — има буден дисплей" if shows else
                                         "пауза — няма дисплей или екранът спи"))
            # пауза не мести next_fetch: при събуждане дърпа веднага, но 429 backoff-ът важи
            if shows and now_m >= next_fetch:
                try:
                    last_usage = uc.fetch_usage()
                    fresh = True
                    penalty = 0
                    next_fetch = now_m + API_INTERVAL
                except uc.UsageError as exc:
                    if "429" in str(exc):  # rate limit → отстъпи, кешът покрива
                        penalty = min(penalty * 2 or 1, 30)
                        wait = max(API_INTERVAL * penalty,
                                   getattr(exc, "retry_after", 0) or 0)
                        next_fetch = now_m + wait
                        print(f"[run] usage 429 — backoff {wait}s "
                              f"(рисувам кеш/--)", file=sys.stderr)
                    else:
                        next_fetch = now_m + API_INTERVAL
                        print(f"[run] usage грешка (рисувам кеш/--): {exc}", file=sys.stderr)
            if _stale(last_usage):
                age = datetime.now(timezone.utc) - last_usage.generated_at
                print(f"[run] кешът е {uc._fmt_delta(age)} стар — рисувам '--' "
                      f"вместо замразени числа", file=sys.stderr)
                last_usage = None
            if last_usage is not None:
                last_usage = uc.expire_windows(last_usage, datetime.now(timezone.utc))
                # account (uuid от token-а на числата + статус) влиза в кеша при всеки
                # fetch, а status-ът се пресмята на ВСЕКИ цикъл (и в 429 backoff) —
                # смяна на login насред изчакването не оставя стар `match` на диска
                uc.sync_cache(last_usage, pc.active_account()[0], fresh)
            snap = _snapshot()
            session = _session()
            if any(drv.shows_session_cost for drv in drivers):
                _attach_session_cost(snap, session)
            # веднъж на тик (15 s), точно преди рисуването; devBook сам пита на 10 s
            waiting = feed.read() if feed else []
            for drv in drivers:  # всеки backend независимо; един падне -> другият върви
                drv.tick(last_usage, snap, session, waiting)
            _idle_until(time.monotonic() + INTERVAL, drivers)
    except KeyboardInterrupt:
        print("\n[run] спрян")
    return 0


def main() -> int:
    target = os.environ.get("CLAUDE_USAGE_TARGET", "turing").lower()
    print(f"[run] target={target} — интервал {INTERVAL}s, "
          f"CTX warn {sc.CTX_WARN // 1000}K от {sc.CTX_WARN_SOURCE}")
    if target == "smalltv":
        drivers = [SmallTvDriver()]
    elif target == "both":
        drivers = [TuringDriver(), SmallTvDriver()]
    else:
        drivers = [TuringDriver()]
    return _loop(drivers)


if __name__ == "__main__":
    sys.exit(main())
