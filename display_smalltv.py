#!/usr/bin/env python
"""SmallTV Ultra — HTTP/WiFi transport (втори дисплей).

GeekMagic SmallTV Ultra е самостоятелно WiFi устройство: рендираме 240x240 кадър
на PC-то и го push-ваме по HTTP. API (reverse-engineer-нат от web UI-то):
  - upload : POST /doUpload?dir=/image/   (multipart, поле `file`, JPEG)
  - album  : GET  /set?theme=3            (Photo Album режим)
  - no-auto: GET  /set?i_i=<s>&autoplay=0 (изключва image auto-display)
  - show   : GET  /set?img=/image/<file>
  - delete : GET  /delete?file=<urlencoded>
  - list   : GET  /filelist?dir=/image/

Фиксирано име `dashboard.jpg` -> презаписва (flash е малък, не трупаме файлове).
Транспортът е потвърден end-to-end. Виж work/tomorrow.md.
"""
from __future__ import annotations

import concurrent.futures
import io
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.parse
import urllib.request

from PIL import Image

import ccusage_client as cc
import profile_client as pc
import render as render_mod
import screensaver as saver
import session_client as sc
import usage_client as uc

# IP resolution: env override > текущ/кеширан (ако отговаря) > мрежов scan > default.
# Обикновен потребител не знае какъв IP е дало DHCP-то — затова auto-discovery.
DEFAULT_IP = "192.168.100.3"
_IP_OVERRIDE = os.environ.get("CLAUDE_USAGE_SMALLTV_IP")  # изрично зададен → без scan
IP = _IP_OVERRIDE or DEFAULT_IP   # provisional; resolve_ip() може да го смени
BASE = f"http://{IP}"
IMG_DIR = "/image/"
IMG_NAME = "dashboard.jpg"
IMG_PATH = IMG_DIR + IMG_NAME
JPEG_QUALITY = 90
# Яркост (-10..100, reverse-engineer-нат от web UI: `name="brt"`). 10 е default-а на Ванака.
BRIGHTNESS = int(os.environ.get("CLAUDE_USAGE_SMALLTV_BRIGHTNESS", "10"))
# Screensaver: SmallTV няма истински ScreenOff -> черен кадър + минимална яркост.
SLEEP_BRIGHTNESS = int(os.environ.get("CLAUDE_USAGE_SMALLTV_SLEEP_BRIGHTNESS", "-10"))
# Изглед: 'dash' (default — Turing layout-ът, свит до 240×240: пръстени + focus mode,
# за да показват двата дисплея едно и също), 'lenti' (terminal segmented ленти) или
# 'rings' (стария дублиран 5H/WK). Непознат mode пада на dash.
MODE = os.environ.get("CLAUDE_USAGE_SMALLTV_MODE", "dash").lower()

HERE = os.path.dirname(os.path.abspath(__file__))
BG_240 = os.path.join(HERE, "assets", "background_240.png")
IP_CACHE_PATH = os.path.join(HERE, "work", "smalltv_ip.txt")  # запомнено discovery IP

# Наши файлове за чистене при старт (НЕ user pics като ezgif-*/spaceman.gif!)
_OUR_FILES = ["claude_test.jpg", "screensaver.gif"]
SAVER_NAME = "screensaver.gif"  # GIF-ът на screensaver-а (screensaver.gif_bytes), презаписва се
SAVER_FREE_MARGIN = 8 * 1024  # резерв на flash-а над размера на GIF-а


class SmallTvError(RuntimeError):
    """Мрежова/HTTP грешка към SmallTV."""


_bg = None
_focus_mode = None  # hysteresis state за 'dash' (като lcd._focus_mode на Turing)
_saver_left = False  # screensaver GIF-ът още е на flash-а (трие се след първия render)


def _bg_img() -> Image.Image:
    global _bg
    if _bg is None:
        _bg = Image.open(BG_240).convert("RGB")
    return _bg


def _get(path: str, timeout: int = 8) -> str:
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return r.read().decode("utf-8", "replace")
    except urllib.error.URLError as exc:
        raise SmallTvError(f"GET {path}: {exc}") from exc


def _upload_jpeg(jpeg: bytes, timeout: int = 20) -> None:
    """Multipart POST на JPEG като поле `file` с фиксирано име (презаписва)."""
    _upload(jpeg, IMG_NAME, "image/jpeg", timeout)


def _upload(data: bytes, name: str, ctype: str, timeout: int = 20) -> None:
    boundary = "----claudeusageSmallTV7913"
    pre = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
        f"Content-Type: {ctype}\r\n\r\n"
    ).encode()
    body = pre + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        f"{BASE}/doUpload?dir={IMG_DIR}", data=body, method="POST",
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            r.read()
    except urllib.error.URLError as exc:
        raise SmallTvError(f"upload: {exc}") from exc


def cleanup() -> None:
    """Трие само НАШИ файлове (тестови/стари кадри); user pics остават."""
    for name in _OUR_FILES:
        q = urllib.parse.quote(IMG_DIR + name, safe="")
        try:
            _get(f"/delete?file={q}")
        except SmallTvError:
            pass  # липсва -> ок


# --------------------------------------------------------------------------- #
# IP auto-discovery — намира SmallTV-то по мрежата без ръчно въвеждане на IP
# --------------------------------------------------------------------------- #
def _set_ip(ip: str) -> None:
    global IP, BASE
    IP, BASE = ip, f"http://{ip}"


def _is_smalltv(ip: str, timeout: float = 1.5) -> bool:
    """Недеструктивен probe: GET /set без параметри връща точно 'FAIL' на SmallTV."""
    try:
        with urllib.request.urlopen(f"http://{ip}/set", timeout=timeout) as r:
            return r.read(16).strip() == b"FAIL"
    except (urllib.error.URLError, OSError):
        return False


def _load_cached_ip() -> str | None:
    try:
        with open(IP_CACHE_PATH, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _save_cached_ip(ip: str) -> None:
    try:
        os.makedirs(os.path.dirname(IP_CACHE_PATH), exist_ok=True)
        with open(IP_CACHE_PATH, "w", encoding="utf-8") as f:
            f.write(ip)
    except OSError:
        pass


def _local_prefixes() -> list[str]:
    """/24 префиксът на активния интерфейс (напр. '192.168.100')."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))          # не праща трафик, само избира интерфейс
        ip = s.getsockname()[0]
        s.close()
        return [ip.rsplit(".", 1)[0]]
    except OSError:
        return []


def _port80_open(ip: str, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection((ip, 80), timeout=timeout):
            return True
    except OSError:
        return False


def discover_smalltv() -> str | None:
    """Scan-ва локалния /24: бърз TCP port-80 филтър → /set=='FAIL' identify."""
    for prefix in _local_prefixes():
        hosts = [f"{prefix}.{i}" for i in range(1, 255)]
        with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
            open_hosts = [ip for ip, ok in zip(hosts, ex.map(_port80_open, hosts)) if ok]
        for ip in open_hosts:
            if _is_smalltv(ip):
                return ip
    return None


def resolve_ip(rediscover: bool = False) -> str:
    """Установява работещ IP. Env override печели винаги (без scan)."""
    if _IP_OVERRIDE:
        _set_ip(_IP_OVERRIDE)
        return IP
    if not rediscover and _is_smalltv(IP):   # текущият still живее → бърз път
        return IP
    cached = _load_cached_ip()
    if cached and cached != IP and _is_smalltv(cached):
        _set_ip(cached)
        return IP
    print("[smalltv] търся дисплея по мрежата…")
    found = discover_smalltv()
    if found:
        _set_ip(found)
        _save_cached_ip(found)
        print(f"[smalltv] намерен на {found}")
        return IP
    print(f"[smalltv] не намирам дисплея — на една WiFi мрежа ли сте? "
          f"пробвам default {DEFAULT_IP}", file=sys.stderr)
    _set_ip(DEFAULT_IP)
    return IP


def connect(_port: str = "") -> str:
    """Setup (веднъж): resolve IP + cleanup + Photo Album + изключи image auto-display."""
    resolve_ip()
    print(f"[smalltv] {BASE} — setup (theme=3, autoplay off, brt={BRIGHTNESS})")
    cleanup()
    _get("/set?theme=3")              # Photo Album режим
    _get("/set?i_i=3600&autoplay=0")  # без авто-ротация на картинките
    _get(f"/set?brt={BRIGHTNESS}")    # яркост (default 10 → приятно за вечер)
    return BASE


def render(_handle, usage, snap, session=None) -> None:
    """Рендира 240x240 кадър и го push-ва: upload -> show.

    Profile (email/org) се чете на всеки tick през pc.get_profile() — реагира
    на `claude login` без рестарт. Mtime-кешът прави това евтино (без HTTP при
    непроменени credentials).
    Изгледът е по `CLAUDE_USAGE_SMALLTV_MODE`: 'dash' (default) е Turing layout-ът,
    свит до 240×240 — calm (5H/WK + CTX) или focus (голям пръстен + 2 mini), със
    същата hysteresis и auto тема, плюс ред за акаунта (със статуса от pc.numbers_status).
    'lenti' е terminal изгледът от Claude Design handoff-а (3 segmented ленти).
    'rings' връща стария дублиран 5H/WK изглед.
    """
    global _focus_mode
    profile = pc.get_profile()
    if MODE == "lenti":
        frame = render_mod.render_smalltv_lenti(usage, snap, session=session, profile=profile)
    elif MODE == "rings":
        frame = render_mod.render_smalltv(usage, snap, _bg_img(), profile=profile)
    else:
        _focus_mode = render_mod.pick_focus_mode(usage, session, _focus_mode)
        frame = render_mod.render_dashboard(usage, snap, 240, 240, profile=profile,
                                            session=session, mode=_focus_mode,
                                            account=pc.numbers_status(usage))
    buf = io.BytesIO()
    frame.save(buf, format="JPEG", quality=JPEG_QUALITY)
    _upload_jpeg(buf.getvalue())
    _get("/set?img=" + urllib.parse.quote(IMG_PATH, safe=""))
    global _saver_left
    if _saver_left:  # първият кадър след анимацията: GIF-ът вече не се показва
        _delete_saver()
        _saver_left = False


def screen_off(_handle) -> None:
    """Screensaver ON: черен кадър (същото име -> презапис, без трупане на flash) + brt min.

    Един upload при заспиване, после нищо до събуждане -> flash-ът почива цяла нощ.
    """
    buf = io.BytesIO()
    Image.new("RGB", (240, 240), (0, 0, 0)).save(buf, format="JPEG", quality=JPEG_QUALITY)
    _upload_jpeg(buf.getvalue())
    _get("/set?img=" + urllib.parse.quote(IMG_PATH, safe=""))
    _get(f"/set?brt={SLEEP_BRIGHTNESS}")
    _delete_saver()  # анимацията свърши -> flash-ът си връща ~80 KB


def _saver_kb_on_device() -> int | None:
    """Размерът (KB) на screensaver GIF-а според /filelist; None ако го няма."""
    html = _get("/filelist?dir=" + IMG_DIR)
    m = re.search(re.escape(SAVER_NAME) + r"</a></td><td>(\d+)<", html)
    return int(m.group(1)) if m else None


def _delete_saver() -> None:
    try:
        _get("/delete?file=" + urllib.parse.quote(IMG_DIR + SAVER_NAME, safe=""))
    except SmallTvError:
        pass  # липсва -> ок


def screen_saver(handle, idx: int) -> bool:
    """Screensaver анимация: сцена `idx` като зациклен GIF, качен веднъж -> ESP-то го върти.

    Flash-ът е почти пълен с чужди картинки, а upload, който не се побира, връща OK и
    оставя празен файл (видяно на живо). Затова: трием стария, сверяваме свободното място
    (/space.json) и след upload-а — размера в /filelist. При неуспех минава на
    screen_off() и връща False — без повторни upload-и на всеки тик.
    """
    data = saver.gif_bytes(idx)
    why = "няма сцени в assets/screensaver/"
    if data:
        try:
            _delete_saver()
            free = int(json.loads(_get("/space.json")).get("free", 0))
            if free < len(data) + SAVER_FREE_MARGIN:
                why = f"няма място: GIF {len(data) // 1024} KB, свободни {free // 1024} KB"
            else:
                _upload(data, SAVER_NAME, "image/gif", timeout=60)
                if (_saver_kb_on_device() or 0) > 0:
                    global _saver_left
                    _saver_left = True
                    _get("/set?img=" + urllib.parse.quote(IMG_DIR + SAVER_NAME, safe=""))
                    _get(f"/set?brt={BRIGHTNESS}")
                    return True
                _delete_saver()
                why = f"GIF-ът ({len(data) // 1024} KB) се записа празен"
        except (SmallTvError, ValueError) as exc:
            why = f"{type(exc).__name__}: {exc}"
    print(f"[smalltv] screensaver анимация: {why} — черен екран", file=sys.stderr)
    screen_off(handle)
    return False


def screen_on(_handle) -> None:
    """Screensaver OFF: връща нормалната яркост; кадърът идва със следващия render().

    GIF-ът на анимацията се трие: с него на flash-а остават ~24 KB, тясно за презаписа
    на dashboard.jpg. Трием го след render-а (run.py вика render веднага след това).
    """
    _get(f"/set?brt={BRIGHTNESS}")


def render_once() -> int:
    try:
        usage = uc.fetch_usage()
    except uc.UsageError as exc:
        print(f"[smalltv] usage ГРЕШКА: {exc}", file=sys.stderr)
        return 1
    snap = None
    try:
        snap = cc.fetch_snapshot()
    except cc.CcusageError as exc:
        print(f"[smalltv] ccusage недостъпен ({exc})", file=sys.stderr)
    try:
        session = sc.fetch()
    except Exception as exc:  # fail-soft — ambient показва 'no session'
        print(f"[smalltv] session недостъпен ({exc})", file=sys.stderr)
        session = None
    h = connect()
    render(h, usage, snap, session)
    print("[smalltv] Кадър изпратен — провери дисплея.")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    sys.exit(render_once())
