#!/usr/bin/env python
"""Data layer за context tokens на активната Claude Code сесия.

За всеки jsonl в ~/.claude/projects/*/ с запис до CONTEND_SEC (по timestamp-а на
записите, не по mtime) парсва последния assistant reply и извлича usage → context
input tokens (input_tokens + cache_creation_input_tokens + cache_read_input_tokens).
Това е точно каквото `/context` показва (context прозорецът за следващия prompt).
Показва се най-пълният от тях; `others` казва колко още се състезават.

Няма запис до STALE_AFTER_SEC → None (няма активна сесия → на дисплея "--").
Threshold-ите (WARN / LIMIT) са в input tokens и параметризирани през env.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional, Tuple

HOME = Path(os.environ.get("USERPROFILE", os.path.expanduser("~")))
PROJECTS_DIR = HOME / ".claude" / "projects"

# По-стара от това = "мълчи" (не активна сесия за kill-restart сигнала).
STALE_AFTER_SEC = int(os.environ.get("CLAUDE_USAGE_SESSION_STALE", "300"))  # 5 min
# За „най-пълната" се състезават само сесиите, писали толкова скоро: приключена сесия
# (след /handoff) спира да пише, а иначе би държала „HANDOFF NOW" до STALE_AFTER_SEC.
CONTEND_SEC = 90

# Prag-овете са aligned с oss-skills/context-budget-watch hook-а: той проговаря на
# CLAUDE_HANDOFF_WARN_TOKENS, ако е зададен, иначе на калибрирания threshold = p25 на
# наблюдените compact_boundary.preTokens (clamp 150K..900K, fallback 150K), и говори
# на всеки +200K band над него. Display-ът mirror-ва:
#   WARN   = където hook-ът проговаря
#   LIMIT  = WARN + 200K (hook-ът ескалира на band 1)
# Env CLAUDE_USAGE_CTX_WARN/LIMIT override-ват.
HOOK_CACHE = HOME / ".claude" / "handoffs" / ".context-calibration.json"
HOOK_FLOOR = 150_000
HOOK_BAND = 200_000
HOOK_WARN_VAR = "CLAUDE_HANDOFF_WARN_TOKENS"
CLAUDE_SETTINGS = HOME / ".claude" / "settings.json"
# [int]::TryParse на hook-а: празно място и знак около ASCII цифри, без `_` и `k`
_DOTNET_INT = re.compile(r"[\t-\r ]*[+-]?[0-9]+[\t-\r ]*")
_INT32_MAX = 2**31 - 1


def _hook_threshold() -> Optional[int]:
    """Калибрирания warn-prag от context-budget hook-cache; None ако го няма."""
    try:
        data = json.loads(HOOK_CACHE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):  # иначе AttributeError при import → run.py не тръгва
            return None
        t = int(data.get("threshold") or 0)
        return max(HOOK_FLOOR, t) if t else None
    except (OSError, ValueError, TypeError, OverflowError):
        return None


def _settings_env() -> dict:
    """env блокът на ~/.claude/settings.json. Claude Code го подава само на своите процеси,
    а мониторът тръгва от Task Scheduler — затова се чете от файла."""
    try:
        data = json.loads(CLAUDE_SETTINGS.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    env = data.get("env") if isinstance(data, dict) else None
    return env if isinstance(env, dict) else {}


def _hook_override() -> Optional[int]:
    """CLAUDE_HANDOFF_WARN_TOKENS, както го вижда hook-ът: от env блока на settings.json,
    иначе от env-а на процеса. Невалидна стойност в settings.json не пада на процесния
    env — Claude Code я е подменил, и hook-ът минава на калибрацията."""
    env = _settings_env()
    raw = env[HOOK_WARN_VAR] if HOOK_WARN_VAR in env else os.environ.get(HOOK_WARN_VAR)
    if raw is None or not _DOTNET_INT.fullmatch(str(raw)):
        return None
    try:
        n = int(str(raw))
    except ValueError:  # над 4300 цифри int() хвърля, а TryParse връща false
        return None
    return n if 0 < n <= _INT32_MAX else None


def _env_int_or(name: str, default: int) -> int:
    """Env override; 0/празно/invalid → default."""
    try:
        return int(os.environ.get(name, "") or 0) or default
    except ValueError:
        return default


def _ctx_warn() -> Tuple[int, str]:
    for value, source in ((_env_int_or("CLAUDE_USAGE_CTX_WARN", 0), "CLAUDE_USAGE_CTX_WARN"),
                          (_hook_override(), HOOK_WARN_VAR),
                          (_hook_threshold(), "калибрацията на hook-а")):
        if value:
            return value, source
    return HOOK_FLOOR, "floor-а на hook-а"


CTX_WARN, CTX_WARN_SOURCE = _ctx_warn()
CTX_LIMIT = _env_int_or("CLAUDE_USAGE_CTX_LIMIT", CTX_WARN + HOOK_BAND)

# Последният assistant reply обикновено е <5KB; 64KB tail е с голям запас.
_TAIL_BYTES = 64 * 1024


@dataclass
class SessionCtx:
    tokens: int              # input tokens за следващия prompt = /context
    project_slug: str        # jsonl parent dir (Claude Code slug на репото)
    session_id: str          # jsonl uuid
    updated_at: datetime     # последна активност (виж _last_entry_ts)
    model: Optional[str]     # модел на последния reply, ако имаме
    others: int = 0          # още активни сесии освен показаната (виж fetch)


_SESSIONS = "*/*.jsonl"
# subagent-и и workflow агенти: <slug>/<sid>/subagents/[workflows/wf_*/]agent-*.jsonl
# (без journal.jsonl на workflow-а: няма timestamp, би будил само по mtime)
_SUBAGENT_FILES = "subagents/**/agent-*.jsonl"
_SUBAGENTS = "*/*/" + _SUBAGENT_FILES


def _jsonls_with_mtime(*patterns: str) -> List[Tuple[Path, float]]:
    """jsonl-ите в ~/.claude/projects по patterns (default: само сесиите) с mtime."""
    if not PROJECTS_DIR.is_dir():
        return []
    out = []
    for pattern in patterns or (_SESSIONS,):
        for f in PROJECTS_DIR.glob(pattern):
            try:
                out.append((f, f.stat().st_mtime))
            except OSError:
                continue
    return out


def transcripts_mtime(ctx: SessionCtx) -> float:
    """Най-новият mtime на транскрипта на сесията и на нейните subagent-и; 0 ако няма.

    Subagent харчи, без да пише в главния транскрипт — без него цената би стояла.
    """
    base = f"{ctx.project_slug}/{ctx.session_id}"
    files = _jsonls_with_mtime(f"{base}.jsonl", f"{base}/{_SUBAGENT_FILES}")
    return max((m for _, m in files), default=0.0)


def last_activity() -> Optional[datetime]:
    """Кога последно е писала НЯКОЯ Claude Code сесия (CLI или Desktop) или неин
    subagent — най-новият timestamp на запис (_last_entry_ts), като в fetch. None ако
    няма сесии изобщо. Ползва се за screensaver-а: по mtime метаданните в стари сесии
    го будят, а дълъг subagent държи главния транскрипт без нови записи с часове.
    """
    newest = None
    files = _jsonls_with_mtime(_SESSIONS, _SUBAGENTS)
    for f, m in sorted(files, key=lambda fm: fm[1], reverse=True):
        # записът е писан преди mtime-а на файла си → по-старите файлове не могат да бият
        if newest is not None and m <= newest:
            break
        at = _last_entry_ts(_tail_lines(f)) or m
        newest = at if newest is None else max(newest, at)
    return None if newest is None else datetime.fromtimestamp(newest, timezone.utc)


def _tail_lines(path: Path, max_bytes: int = _TAIL_BYTES) -> List[str]:
    """Последните ~max_bytes байта → комплетни редове (без съсечен префикс)."""
    try:
        size = path.stat().st_size
    except OSError:
        return []
    start = max(0, size - max_bytes)
    try:
        with path.open("rb") as fh:
            fh.seek(start)
            data = fh.read()
    except OSError:  # изтрит между glob и open / заключен — не бива да гаси и другите сесии
        return []
    # ако сме зачукнали среден ред — изхвърляме първия непълен
    if start > 0:
        i = data.find(b"\n")
        if i >= 0:
            data = data[i + 1:]
    return [ln.decode("utf-8", errors="replace") for ln in data.splitlines() if ln.strip()]


def _json_obj(line: str) -> Optional[dict]:
    """JSONL ред → обект; None за невалиден JSON или не-обект.

    Един такъв ред в опашката иначе хвърля от `.get` и гаси fetch() за всички сесии.
    """
    try:
        obj = json.loads(line)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


def _tokens(usage: dict, key: str) -> int:
    """Брояч от usage; null / липсващ / не-int → 0."""
    v = usage.get(key)
    return v if isinstance(v, int) else 0


def _extract_usage(line: str) -> Optional[Tuple[int, Optional[str]]]:
    """От JSONL ред → (context_input_tokens, model), ако е assistant reply с usage.

    `<synthetic>` reply-ите (API грешка, прекъсване, …) не са измерване — usage-ът им
    е нулев и иначе сваля CTX на 0K до следващия истински reply.
    """
    obj = _json_obj(line)
    if obj is None or obj.get("type") != "assistant":
        return None
    msg = obj.get("message")
    usage = msg.get("usage") if isinstance(msg, dict) else None
    if not isinstance(usage, dict) or not usage or msg.get("model") == "<synthetic>":
        return None
    total = (_tokens(usage, "input_tokens")
             + _tokens(usage, "cache_creation_input_tokens")
             + _tokens(usage, "cache_read_input_tokens"))
    model = msg.get("model")
    return total, model if isinstance(model, str) else None


def _is_compact_boundary(line: str) -> bool:
    """True ако редът е /compact граница (summary) → контекстът е ресетнат.

    Всичко ПРЕДИ такъв ред е от старата сесия. Claude Code маркира summary-то
    с `isCompactSummary: true` (валидно и за ръчен `/compact`, и за auto-compact).
    """
    obj = _json_obj(line)
    return obj is not None and obj.get("isCompactSummary") is True


def _last_entry_ts(lines: List[str]) -> Optional[float]:
    """Най-новият `timestamp` в опашката, epoch секунди. None ако няма.

    Mtime не е активност: Claude Code дописва в стари сесии метаданни без timestamp
    (`last-prompt`, `cost-state`, …) часове и дни по-късно. Максимумът, не последният
    ред: някои редове (`hook_success`, `stop_hook_summary`) идват със заден timestamp.
    """
    newest = None
    for line in lines:
        obj = _json_obj(line)
        ts = obj.get("timestamp") if obj is not None else None
        if isinstance(ts, str):
            try:
                t = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            newest = t if newest is None else max(newest, t)
    return newest


def fetch() -> Optional[SessionCtx]:
    """Най-пълният контекст сред сесиите, писали до CONTEND_SEC. None ако няма активна.

    Най-пълната е тази, която иска handoff. Ако никоя не е писала толкова скоро —
    последно писалата до STALE_AFTER_SEC. `others` = колко още се състезават.
    Активността е по timestamp-а на записите (_last_entry_ts); mtime само пресява.
    """
    now = datetime.now(timezone.utc).timestamp()
    recent = []
    for f, m in _jsonls_with_mtime():
        if now - m > STALE_AFTER_SEC:
            continue
        lines = _tail_lines(f)
        at = _last_entry_ts(lines) or m
        if now - at <= STALE_AFTER_SEC:
            recent.append((f, at, lines))
    if not recent:
        return None
    contenders = ([r for r in recent if now - r[1] <= CONTEND_SEC]
                  or [max(recent, key=lambda r: r[1])])
    ctxs = [c for c in (_read_ctx(*r) for r in contenders) if c]
    if not ctxs:
        return None
    top = max(ctxs, key=lambda c: (c.tokens, c.updated_at))
    top.others = len(ctxs) - 1
    return top


def _read_ctx(path: Path, at: float, lines: List[str]) -> Optional[SessionCtx]:
    """Контекстът на една сесия от опашката (`lines`) на jsonl-а ѝ; `at` — последна активност.

    Обхожда опашката назад и връща usage-а на **най-новия assistant reply**.
    Ако удари `/compact` граница ПРЕДИ такъв reply → контекстът е току-що ресетнат,
    а единственият по-стар assistant reply е пред-compact пикът (напр. 250K). В тоя
    прозорец (между /compact и първия нов reply) рапортуваме 0, иначе дисплеят виси
    на стария връх и "не се занулява" след compact.
    """
    updated_at = datetime.fromtimestamp(at, timezone.utc)
    compacted = False
    for line in reversed(lines):
        if not compacted and _is_compact_boundary(line):
            # Прекрачихме compact граница без да сме намерили нов reply → reset.
            # Продължаваме само за да вземем модела (за хедъра) от стария reply.
            compacted = True
            continue
        parsed = _extract_usage(line)
        if parsed is None:
            continue
        tokens, model = parsed
        return SessionCtx(
            tokens=0 if compacted else tokens,
            project_slug=path.parent.name,
            session_id=path.stem,
            updated_at=updated_at,
            model=model,
        )
    if compacted:
        # compact граница, но нямаме дори стар reply в опашката за модела → пак reset
        return SessionCtx(0, path.parent.name, path.stem, updated_at, None)
    return None


def status_for(tokens: int) -> str:
    """'safe' | 'warn' | 'critical' bucket за цвят / badge."""
    if tokens >= CTX_LIMIT:
        return "critical"
    if tokens >= CTX_WARN:
        return "warn"
    return "safe"


def display_slug(slug: str) -> str:
    """Grubby Claude-Code slug → четимо име. Пример:

    'D--Projects-personal-projects-claude-code-usage-monitoring'
       → 'code-usage-monitoring'
    """
    # ~/.claude/projects конвенция: '--' раздели path сегментите (drive : path).
    # Взимаме последния фрагмент (същинското име на репото), после ако е дълго —
    # клипваме последните няколко '-' сегмента.
    parts = slug.split("--")
    last = parts[-1] if parts else slug
    segs = last.split("-")
    if len(segs) > 2:
        return "-".join(segs[-2:])
    return last


def _cli() -> int:
    print(f"WARN:    {CTX_WARN} ({CTX_WARN_SOURCE})")
    print(f"LIMIT:   {CTX_LIMIT}")
    ctx = fetch()
    if ctx is None:
        print("(no active session in last 5 min)")
        return 1
    kb = ctx.tokens / 1000
    print(f"CTX: {kb:.1f}K tokens  ({status_for(ctx.tokens)})")
    print(f"session: {ctx.session_id}  (+{ctx.others} други активни)")
    print(f"project: {ctx.project_slug} → {display_slug(ctx.project_slug)}")
    print(f"model:   {ctx.model or '--'}")
    print(f"updated: {ctx.updated_at.astimezone():%Y-%m-%d %H:%M:%S}")
    return 0


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    sys.exit(_cli())
