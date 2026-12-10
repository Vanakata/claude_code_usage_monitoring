#!/usr/bin/env python
"""ccusage data layer — вади реални Claude usage метрики през `ccusage --json`.

Това е САМО data слоят: subprocess към ccusage, парс в dataclass-ове.
Никакъв дисплей тук — render.py чете Snapshot-а директно.

Архитектура:
    ccusage blocks/daily --json  ->  parse  ->  Snapshot
    ccusage session --id --json  ->  SessionCostCache  ->  Snapshot.session_cost
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import FrozenSet, List, Optional

# 5-часовият прозорец на Claude billing блоковете.
BLOCK_WINDOW = timedelta(hours=5)

# Най-лошият случай на едно извикване: TIMEOUT + taskkill + drain ≈ 40s, далеч под
# WATCHDOG_SEC в run.py.
CCUSAGE_TIMEOUT_SEC = 30
_DRAIN_SEC = 5

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

# Цената на активна сесия расте с всеки ход, а `ccusage session` е ~2.5 s при тик от 15 s.
SESSION_COST_REFRESH_SEC = 60
# Id-то идва от име на файл и отива в команда, пусната през cmd.exe (shell=True).
_SESSION_ID = re.compile(r"[0-9A-Fa-f]{8}(-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}")


class CcusageError(RuntimeError):
    """ccusage липсва, гръмна или върна боклук."""


# --------------------------------------------------------------------------- #
# subprocess + raw JSON
# --------------------------------------------------------------------------- #
def _kill_tree(proc: subprocess.Popen) -> str:
    """Връща причината, ако taskkill не успя ("" иначе).

    ccusage 20.x е node launcher, който пуска native binary и го чака:
    Windows python -> cmd.exe -> node -> ccusage.exe, POSIX python -> node -> ccusage.
    На Windows -> taskkill /T. Той не следва stale ParentProcessId: сирак, чийто мъртъв
    родител е имал PID-а на proc, оцелява (проверено).
    На POSIX proc.kill() убива само node; native child-ът остава сирак до края си
    (таванът важи — drain-ът е с timeout).
    """
    failure = ""
    if os.name == "nt":
        try:
            r = subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=_DRAIN_SEC,
                creationflags=_NO_WINDOW,
            )
            if r.returncode != 0:
                err = " ".join(r.stderr.decode("oem", errors="replace").split())[:200]
                failure = f"taskkill код {r.returncode}: {err}"
        except (OSError, subprocess.TimeoutExpired) as exc:
            failure = f"taskkill: {exc}"
    proc.kill()
    return failure


def _run_ccusage(*args: str) -> dict:
    """Пуска `ccusage <args> --json` и връща парснатия JSON."""
    exe = shutil.which("ccusage")
    if exe is None:
        raise CcusageError(
            "ccusage не е намерен в PATH. Инсталирай го: npm i -g ccusage"
        )

    cmd = [exe, *args, "--json"]
    # ccusage търси JSONL-ите в $CLAUDE_CONFIG_DIR/projects/, а не в ~/.claude/projects/
    # по default. Без тоя env returns празен {"daily": [], "blocks": []} — виж run.log
    # „ccusage недостъпен" тикове. Фиксваме го само за това subprocess извикване.
    env = dict(os.environ)
    env.setdefault("CLAUDE_CONFIG_DIR",
                   str(os.path.join(os.path.expanduser("~"), ".claude")))
    try:
        # На Windows ccusage е .cmd shim -> нужен е shell за изпълнение.
        # CREATE_NO_WINDOW: собствена невидима конзола. Ако python бъде убит, докато ccusage
        # върви (watchdog, restart.ps1), node остава; закачен към конзолата на autostart
        # task-а (conhost --headless живее до последния закачен процес), той държи task-а
        # Running и IgnoreNew глътва рестарта.
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=(os.name == "nt"),
            env=env,
            creationflags=_NO_WINDOW,
        )
    except FileNotFoundError as exc:  # pragma: no cover - покрито от which() горе
        raise CcusageError(f"ccusage не може да се изпълни: {exc}") from exc

    # Не subprocess.run(timeout=): на Windows той убива само cmd.exe и после чака
    # pipe-овете на node без таван.
    try:
        stdout, stderr = proc.communicate(timeout=CCUSAGE_TIMEOUT_SEC)
    except subprocess.TimeoutExpired as exc:
        kill_failure = _kill_tree(proc)
        try:
            proc.communicate(timeout=_DRAIN_SEC)
        except subprocess.TimeoutExpired:
            raise CcusageError(
                f"ccusage не отговори за {CCUSAGE_TIMEOUT_SEC}s, а след kill на дървото "
                f"pipe-овете останаха отворени още {_DRAIN_SEC}s — жив процес сирак"
                + (f" ({kill_failure})" if kill_failure else "")
            ) from exc
        raise CcusageError(f"ccusage не отговори за {CCUSAGE_TIMEOUT_SEC}s") from exc

    if proc.returncode != 0:
        raise CcusageError(
            f"ccusage {' '.join(args)} върна код {proc.returncode}: "
            f"{stderr.strip()[:200]}"
        )

    try:
        return json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise CcusageError(f"невалиден JSON от ccusage: {exc}") from exc


# --------------------------------------------------------------------------- #
# dataclasses
# --------------------------------------------------------------------------- #
@dataclass
class ActiveBlock:
    """Активният 5-часов billing блок."""
    cost_usd: float
    total_tokens: int
    elapsed_pct: float          # % изтекло от 5h прозореца (по време)
    remaining_min: int          # минути до края на прозореца
    projected_cost: Optional[float]      # ccusage прогноза за края на блока
    projected_tokens: Optional[int]
    burn_cost_per_hour: Optional[float]
    models: List[str] = field(default_factory=list)
    unpriced: bool = False      # cost, burn и прогнозата са долна граница (виж _unpriced_in)


@dataclass
class DailySnapshot:
    today_cost: float
    today_tokens: int
    week_cost: float            # сума последни 7 дни (вкл. днес)
    week_tokens: int
    today_unpriced: bool = False
    week_unpriced: bool = False


@dataclass(frozen=True)
class SessionCost:
    cost_usd: float
    total_tokens: int
    models: FrozenSet[str]      # моделите с токени


@dataclass
class Snapshot:
    has_active_block: bool
    block: Optional[ActiveBlock]
    daily: DailySnapshot
    generated_at: datetime
    unpriced_models: FrozenSet[str] = frozenset()
    session_cost: Optional[SessionCost] = None    # на показаната сесия

    @property
    def session_unpriced(self) -> bool:
        return (self.session_cost is not None
                and not self.unpriced_models.isdisjoint(self.session_cost.models))


# --------------------------------------------------------------------------- #
# parsing
# --------------------------------------------------------------------------- #
def _parse_iso(ts: str) -> datetime:
    """ISO timestamp с 'Z' -> timezone-aware datetime."""
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


_TOKEN_FIELDS = ("inputTokens", "outputTokens", "cacheCreationTokens", "cacheReadTokens")


def _tokens(row: dict) -> int:
    return sum(int(row.get(k) or 0) for k in _TOKEN_FIELDS)


def _unpriced_in(days: List[dict]) -> FrozenSet[str]:
    """Моделите с токени, но с цена 0 в daily `modelBreakdowns`.

    Такъв модел ccusage не познава (нов модел, стара ценова таблица) и го брои за $0,
    т.е. сумите излизат тихо по-ниски. `blocks --json` няма цена по модел (и с
    `--breakdown`), затова блокът се засича по daily: цената зависи само от името.
    """
    return frozenset(
        m.get("modelName", "?")
        for d in days for m in d.get("modelBreakdowns") or []
        if _tokens(m) > 0 and float(m.get("cost") or 0) <= 0
    )


def _parse_active_block(blocks_json: dict, now: datetime,
                        unpriced_models: FrozenSet[str]) -> Optional[ActiveBlock]:
    blocks = blocks_json.get("blocks", [])
    active = next(
        (b for b in blocks if b.get("isActive") and not b.get("isGap")), None
    )
    if active is None:
        return None

    start = _parse_iso(active["startTime"])
    end = _parse_iso(active["endTime"])
    window = (end - start) or BLOCK_WINDOW
    elapsed_pct = max(0.0, min(100.0, (now - start) / window * 100.0))
    remaining_min = max(0, int((end - now).total_seconds() // 60))

    projection = active.get("projection") or {}
    burn = active.get("burnRate") or {}
    models = list(active.get("models", []))

    return ActiveBlock(
        cost_usd=float(active.get("costUSD", 0.0)),
        total_tokens=int(active.get("totalTokens", 0)),
        elapsed_pct=elapsed_pct,
        remaining_min=remaining_min,
        projected_cost=projection.get("totalCost"),
        projected_tokens=projection.get("totalTokens"),
        burn_cost_per_hour=burn.get("costPerHour"),
        models=models,
        unpriced=not unpriced_models.isdisjoint(models),
    )


def _week_days(daily_json: dict, now: datetime) -> List[dict]:
    week_start = (now.astimezone().date() - timedelta(days=6)).strftime("%Y-%m-%d")
    return [d for d in daily_json.get("daily", []) if d.get("period", "") >= week_start]


def _parse_daily(daily_json: dict, now: datetime,
                 week_unpriced: FrozenSet[str]) -> DailySnapshot:
    days = daily_json.get("daily", [])
    today_str = now.astimezone().strftime("%Y-%m-%d")

    today = next((d for d in days if d.get("period") == today_str), None)
    today_cost = float(today.get("totalCost", 0.0)) if today else 0.0
    today_tokens = int(today.get("totalTokens", 0)) if today else 0

    week = _week_days(daily_json, now)
    week_cost = sum(float(d.get("totalCost", 0.0)) for d in week)
    week_tokens = sum(int(d.get("totalTokens", 0)) for d in week)

    return DailySnapshot(
        today_cost=today_cost,
        today_tokens=today_tokens,
        week_cost=week_cost,
        week_tokens=week_tokens,
        today_unpriced=bool(today and _unpriced_in([today])),
        week_unpriced=bool(week_unpriced),
    )


def fetch_snapshot() -> Snapshot:
    """Дърпа пресни данни от ccusage и ги парсва (без кеш)."""
    now = datetime.now(timezone.utc)
    blocks_json = _run_ccusage("blocks")
    daily_json = _run_ccusage("daily")

    # Без това поле с null/грешен тип излита покрай run._snapshot (хваща само
    # CcusageError) и убива loop-а за двата дисплея.
    try:
        # Само седмицата: активният блок е в нея, а стар ден с повреден ред иначе
        # би гасил всички суми завинаги (daily връща цялата история).
        unpriced = _unpriced_in(_week_days(daily_json, now))
        block = _parse_active_block(blocks_json, now, unpriced)
        daily = _parse_daily(daily_json, now, unpriced)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise CcusageError(f"неочакван JSON от ccusage: {exc!r}") from exc
    return Snapshot(
        has_active_block=block is not None,
        block=block,
        daily=daily,
        generated_at=now,
        unpriced_models=unpriced,
    )


def _parse_session(session_json: dict) -> SessionCost:
    """`ccusage session --id <sid> --json`.

    Сумата е `totalCost`: `costUSD` на редовете в `entries` е винаги 0.0 (поле за
    показване). `--id` брои и subagent-ите и workflow агентите на сесията (сверено
    по токени с транскриптите, ccusage 20.0.14).
    """
    return SessionCost(
        cost_usd=float(session_json["totalCost"]),
        total_tokens=int(session_json["totalTokens"]),
        models=frozenset(e.get("model", "?") for e in session_json.get("entries") or []
                         if _tokens(e) > 0),
    )


def _fetch_session_cost(session_id: str) -> SessionCost:
    if not _SESSION_ID.fullmatch(session_id):
        raise CcusageError(f"session id, който не е uuid: {session_id[:60]!r}")
    session_json = _run_ccusage("session", "--id", session_id)
    if session_json is None:
        # Показваната сесия винаги има reply с usage: ccusage чете друга папка с проекти.
        raise CcusageError(f"ccusage не познава сесия {session_id} (CLAUDE_CONFIG_DIR?)")
    try:
        return _parse_session(session_json)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise CcusageError(f"неочакван JSON от ccusage session: {exc!r}") from exc


@dataclass
class _CachedCost:
    mtime: Optional[float] = None
    fetched_at: float = float("-inf")
    cost: Optional[SessionCost] = None


class SessionCostCache:
    """Цената на сесиите, кеширана по session id и mtime на транскриптите.

    Активна сесия мени mtime на всеки ход: ccusage се вика най-много веднъж на
    SESSION_COST_REFRESH_SEC за сесия, а нова сесия — веднага. Показваната сесия се
    сменя между паралелните, затова се помнят последните MAX_SESSIONS. След грешка
    сесията пази последната добра цена и пробва пак след SESSION_COST_REFRESH_SEC.
    """

    MAX_SESSIONS = 8

    def __init__(self):
        self._entries: "OrderedDict[str, _CachedCost]" = OrderedDict()

    def get(self, session_id: str, mtime: float) -> Optional[SessionCost]:
        entry = self._entries.setdefault(session_id, _CachedCost())
        self._entries.move_to_end(session_id)
        if len(self._entries) > self.MAX_SESSIONS:
            self._entries.popitem(last=False)
        now = time.monotonic()
        if mtime == entry.mtime or now - entry.fetched_at < SESSION_COST_REFRESH_SEC:
            return entry.cost
        entry.fetched_at, entry.mtime = now, None
        entry.cost = _fetch_session_cost(session_id)
        entry.mtime = mtime
        return entry.cost


# --------------------------------------------------------------------------- #
# helpers за форматиране
# --------------------------------------------------------------------------- #
def format_tokens(n: int) -> str:
    """1_234_567 -> '1.2M', 12_345 -> '12.3K'."""
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


# --------------------------------------------------------------------------- #
# верификация без дисплей
# --------------------------------------------------------------------------- #
def _ge(unpriced: bool) -> str:
    return "≥" if unpriced else ""


def _print_snapshot() -> int:
    try:
        snap = fetch_snapshot()
    except CcusageError as exc:
        print(f"[ccusage] ГРЕШКА: {exc}", file=sys.stderr)
        return 1

    print("=== Claude usage snapshot ===")
    print(f"генериран: {snap.generated_at.astimezone():%Y-%m-%d %H:%M:%S}")
    if snap.unpriced_models:
        print(f"модели без цена (≥ = сумата е долна граница): "
              f"{', '.join(sorted(map(str, snap.unpriced_models)))}")
    if snap.block:
        b = snap.block
        print("\n5h блок (активен):")
        print(f"  cost          : {_ge(b.unpriced)}${b.cost_usd:.2f}")
        print(f"  tokens        : {format_tokens(b.total_tokens)} ({b.total_tokens})")
        print(f"  прозорец      : {b.elapsed_pct:.0f}% изтекъл, {b.remaining_min} мин остават")
        if b.projected_cost is not None:
            print(f"  прогноза cost : {_ge(b.unpriced)}${b.projected_cost:.2f}")
        if b.burn_cost_per_hour is not None:
            print(f"  burn rate     : {_ge(b.unpriced)}${b.burn_cost_per_hour:.2f}/час")
        print(f"  модели        : {', '.join(b.models) or '-'}")
    else:
        print("\n5h блок: НЯМА активен (между сесии)")

    d = snap.daily
    print("\nДнес:")
    print(f"  cost   : {_ge(d.today_unpriced)}${d.today_cost:.2f}")
    print(f"  tokens : {format_tokens(d.today_tokens)}")
    print("\nСедмица (7 дни):")
    print(f"  cost   : {_ge(d.week_unpriced)}${d.week_cost:.2f}")
    print(f"  tokens : {format_tokens(d.week_tokens)}")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    sys.exit(_print_snapshot())
