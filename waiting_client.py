#!/usr/bin/env python
"""Data layer за Claude сесиите, които чакат теб — от devBook (`GET /api/sessions`).

devBook е локалното .NET API над session файловете на Claude Code (127.0.0.1:5217).
Пуска се на ръка, не при логин -> недостъпен devBook е нормално състояние: fetch()
хвърля DevBookError, run.py рисува само бюджета и пише ред в лога при смяната.

„Чака“ = `state == "waiting"` с вид approval (permission prompt), answer
(AskUserQuestion) или action (Desktop turn, спрял на нещо твое). `wait: null` е
отворен `/config` или `/model` панел — не те чака, не се брои. „Твой ход“ на devBook
(idle отскоро) също не: той е догадка по времето, не статус.

Редът е правилото на клавиша на devBook „следващата, която ме чака“: approval ->
answer -> action, в рамките на вида най-старата първа. Първата в списъка е тази, към
която води клавишът.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional

DEVBOOK_URL = os.environ.get("CLAUDE_USAGE_DEVBOOK_URL", "http://127.0.0.1:5217").rstrip("/")
# devBook обикновено е спрян, а Windows повтаря SYN-а към затворен loopback порт и казва
# „refused“ чак след ~2 s -> тикът (и гъбите между тиковете) би губил толкова всеки път.
# Слушащ devBook приема връзката веднага, затова connect-ът има собствен кратък таван.
CONNECT_SEC = 0.5
# Отговорът: devBook чака lock-а на транскриптите до 1 s.
TIMEOUT_SEC = 2.0
# Бързо одобрение е waiting -> busy за 1-2 s. Сесия влиза в списъка, чак след като
# чака толкова (по statusUpdatedAt), иначе екранът се мята на чакащите за цял тик.
ENTER_AFTER_SEC = int(os.environ.get("CLAUDE_USAGE_WAIT_ENTER_SEC", "10"))
# Спрял Desktop turn остава „action“, докато не отвориш сесията в Desktop: изоставен таб
# иначе държи екрана буден на чакащите безкрайно (решение на Иван, 14.12). Само за action.
ACTION_MAX_SEC = 2 * 3600

KIND_ORDER = {"approval": 0, "answer": 1, "action": 2}

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_PATH_SEP = re.compile(r"[\\/]+")


class DevBookError(Exception):
    """devBook не отговаря или отговорът не е във формата, който познаваме."""


@dataclass(frozen=True)
class WaitingSession:
    project: str               # папката от cwd (devBook я дава като `project`)
    kind: str                  # "approval" | "answer" | "action" (KIND_ORDER)
    since: Optional[datetime]  # aware; (action: turn.endedAt) -> statusUpdatedAt -> updatedAt -> startedAt
    title: Optional[str]       # заглавието на разговора, иначе името на сесията
    pid: int


def fetch(now: Optional[datetime] = None) -> List[WaitingSession]:
    """Чакащите от поне ENTER_AFTER_SEC, подредени. DevBookError, ако devBook мълчи."""
    now = now or datetime.now(timezone.utc)
    return [s for s in parse(_get()) if is_due(s, now)]


def _target():
    """(хост, порт, път) от DEVBOOK_URL."""
    try:
        url = urllib.parse.urlsplit(DEVBOOK_URL)
        port = 80 if url.port is None else url.port
    except ValueError as exc:  # „[::1“, порт извън 0..65535 или не е число
        raise DevBookError(f"CLAUDE_USAGE_DEVBOOK_URL: {exc}") from exc
    if url.scheme != "http" or not url.hostname:
        raise DevBookError(f"CLAUDE_USAGE_DEVBOOK_URL не е http://хост:порт: {DEVBOOK_URL!r}")
    return url.hostname, port, url.path + "/api/sessions"


def _get():
    # http.client, не urllib: отделен timeout за connect и без proxy — системният или
    # HTTP(S)_PROXY на служебна машина иначе праща и 127.0.0.1 навън
    host, port, path = _target()
    conn, step = None, "connect"  # спрян devBook е timeout на connect-а, висящ — на отговора
    try:
        conn = http.client.HTTPConnection(host, port, timeout=CONNECT_SEC)
        conn.connect()
        step = "отговор"
        conn.sock.settimeout(TIMEOUT_SEC)
        conn.request("GET", path, headers={"Accept": "application/json"})
        resp = conn.getresponse()
        status, body = resp.status, resp.read()
    # OSError: refused, timeout, RemoteDisconnected. HTTPException: IncompleteRead,
    # BadStatusLine, InvalidURL (интервал в хоста). ValueError: хост, който idna не
    # кодира („127..0.1“), път, който не е ASCII.
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise DevBookError(f"{step}: {type(exc).__name__}: {exc}") from exc
    finally:
        if conn is not None:
            conn.close()
    if status != 200:
        raise DevBookError(f"HTTP {status}")
    try:
        return json.loads(body)
    except ValueError as exc:
        raise DevBookError(f"отговорът не е JSON: {exc}") from exc


def parse(payload) -> List[WaitingSession]:
    """Всички чакащи от отговора на /api/sessions, подредени (без прага)."""
    try:
        found = [_session(project, item)
                 for project in payload["projects"]
                 for item in project["sessions"]
                 if item["state"] == "waiting" and item.get("wait") in KIND_ORDER]
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise DevBookError(f"непознат формат на /api/sessions: {exc!r}") from exc
    return sorted(found, key=_order)


def is_due(session: WaitingSession, now: datetime) -> bool:
    """Брои ли се сега: чака поне ENTER_AFTER_SEC, а действие — под ACTION_MAX_SEC.
    Без време не можем да кажем -> брои се."""
    if session.since is None:
        return True
    age = (now - session.since).total_seconds()
    return age >= ENTER_AFTER_SEC and (session.kind != "action" or age < ACTION_MAX_SEC)


def _session(project: dict, item: dict) -> WaitingSession:
    raw = [item.get(k) for k in ("statusUpdatedAt", "updatedAt", "startedAt")]
    turn = item.get("turn")
    if item["wait"] == "action" and isinstance(turn, dict):
        # краят на turn-а по файла на Desktop (lastTurnEdgeAt) — откогато чака действие;
        # statusUpdatedAt е последният запис на статус и може да се е преместил след това
        raw.insert(0, turn.get("endedAt"))
    return WaitingSession(
        project=(_text(project.get("project")) or _folder(item.get("cwd"))
                 or _folder(project.get("cwd")) or "?"),
        kind=item["wait"],
        since=next((t for t in map(_time, raw) if t), None),
        title=_text(item.get("title")) or _text(item.get("name")),
        pid=int(item.get("pid") or 0))


def _order(s: WaitingSession):
    return KIND_ORDER[s.kind], s.since is None, s.since or _EPOCH, s.pid


def _text(value) -> Optional[str]:
    if not isinstance(value, str):
        return None
    return " ".join(value.split()) or None


def _folder(cwd) -> Optional[str]:
    if not isinstance(cwd, str):
        return None
    parts = [p for p in _PATH_SEP.split(cwd) if p]
    return parts[-1] if parts else None


def _time(raw) -> Optional[datetime]:
    """ISO време от devBook. Той пише локално време с offset (`.LocalDateTime`);
    без offset приемаме локално, не UTC."""
    if not isinstance(raw, str):
        return None
    try:
        t = datetime.fromisoformat(raw)
        return (t if t.tzinfo else t.astimezone()).astimezone(timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def _cli() -> int:
    print(f"devBook: {DEVBOOK_URL}  (праг {ENTER_AFTER_SEC} s)")
    now = datetime.now(timezone.utc)
    try:
        waiting = parse(_get())
    except DevBookError as exc:
        print(f"недостъпен: {exc}")
        return 1
    if not waiting:
        print("(никоя сесия не чака)")
    for s in waiting:
        age = f"{(now - s.since).total_seconds():.0f}s" if s.since else "?"
        mark = "" if is_due(s, now) else "  (под прага)"
        print(f"{s.kind:9} {age:>7}  {s.project:24} {s.title or ''}{mark}")
    return 0


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    sys.exit(_cli())
