#!/usr/bin/env python
"""Реалните Claude /usage rate-limit данни (5h + weekly utilization + reset).

Чете OAuth token-а от ~/.claude/.credentials.json и вика същия endpoint, който
Claude Code `/usage` дърпа:
    GET https://api.anthropic.com/api/oauth/usage
    headers: Authorization: Bearer <token>, anthropic-beta: oauth-2025-04-20

Това е недокументиран endpoint (reverse-engineer-нат от Claude Code extension.js,
v2.1.183). Може да се счупи на Claude Code ъпдейт. Дава точните % като /usage —
за разлика от ccusage approximation, защото лимитът тежи по модел вътрешно.

Response shape (релевантното):
    {"five_hour": {"utilization": 21.0, "resets_at": "...Z"},
     "seven_day": {"utilization": 19.0, "resets_at": "...Z"}, ...}
"""
from __future__ import annotations

import hashlib
import http.client
import json
import os
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Optional



def resolve_credentials_path() -> str:
    """Кой .credentials.json ползваме (приоритет: env > личния dir > default).

    1. CLAUDE_USAGE_CREDENTIALS — пълен път (изрично override).
    2. ~/.claude-personal/.credentials.json, ако съществува (CLAUDE_CONFIG_DIR на
       личния CLI) — дисплеят показва личния акаунт, не служебния.
    3. ~/.claude/.credentials.json — машини без personal dir (лаптопът).
    """
    env = os.environ.get("CLAUDE_USAGE_CREDENTIALS", "").strip()
    if env:
        return os.path.expanduser(env)
    personal = os.path.join(os.path.expanduser("~"), ".claude-personal", ".credentials.json")
    if os.path.isfile(personal):
        return personal
    return os.path.join(os.path.expanduser("~"), ".claude", ".credentials.json")


# Избира се веднъж при import; refresh-ът пише обратно в СЪЩИЯ файл.
CREDENTIALS_PATH = resolve_credentials_path()
print(f"[usage] credentials: {CREDENTIALS_PATH}")  # само пътят, без token-и
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
# Чий е token-ът (account.uuid). Ползва се и от profile_client за email/org.
PROFILE_URL = "https://api.anthropic.com/api/oauth/profile"
# Persist на последния добър fetch — endpoint-ът 429-ва често (bucket-ът се дели
# с Claude Code UI-то) и без диск кеш всеки рестарт на loop-а виси на '--'.
CACHE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "work", "usage_cache.json")
CACHE_MAX_AGE = 12 * 3600  # sec; по-стар кеш подвежда повече, отколкото '--'
OAUTH_BETA = "oauth-2025-04-20"
# OAuth refresh (стойности от Claude Code extension.js)
TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
# platform.claude.com е зад Cloudflare, който реже default "Python-urllib/x.y" UA-то
# с 403 (error code 1010) -> refresh-ът НИКОГА не минаваше и standalone loop-ът
# виждаше 403 при всяко изтичане на token-а. Представяме се като claude-cli.
USER_AGENT = "claude-cli/2.1.289 (external, cli)"


class UsageError(RuntimeError):
    """Липсва token, 401/мрежа, или невалиден отговор.

    retry_after: секундите от Retry-After хедъра при 429 (0/None = няма полезна
    стойност — endpoint-ът често връща 0 и решението остава за backoff-а).
    """

    def __init__(self, *args, retry_after: Optional[int] = None):
        super().__init__(*args)
        self.retry_after = retry_after


@dataclass
class UsageWindow:
    utilization: float          # 0-100 %
    resets_at: Optional[datetime]

    def remaining(self, now: Optional[datetime] = None):
        """timedelta до reset (None ако няма resets_at)."""
        if self.resets_at is None:
            return None
        return self.resets_at - (now or datetime.now(timezone.utc))


@dataclass
class Usage:
    five_hour: UsageWindow
    seven_day: UsageWindow
    generated_at: datetime
    # Акаунтът на token-а, с който са дърпани ТЕЗИ числа ("" = неизвестен: lookup-ът
    # е паднал). checked_at = кога идентичността е вързана към fetch-а; None ако "".
    account_uuid: str = ""
    account_checked_at: Optional[datetime] = None


def _read_creds() -> dict:
    try:
        with open(CREDENTIALS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        raise UsageError(f"не мога да чета {CREDENTIALS_PATH}: {exc}") from exc


def _read_token() -> str:
    tok = (_read_creds().get("claudeAiOauth") or {}).get("accessToken")
    if not tok:
        raise UsageError("няма claudeAiOauth.accessToken в credentials (логнат ли си в Claude?)")
    return tok


def refresh_token() -> str:
    """Refresh-ва OAuth access token-а през TOKEN_URL и презаписва credentials.

    За 24/7 standalone (без пуснат Claude Code) access token-ът изтича; това
    го подновява с refresh_token-а от credentials.
    """
    cred = _read_creds()
    oauth = cred.get("claudeAiOauth") or {}
    rt = oauth.get("refreshToken")
    if not rt:
        raise UsageError("няма refreshToken в credentials — не мога да refresh-на")
    scopes = oauth.get("scopes") or []
    body = json.dumps({
        "grant_type": "refresh_token",
        "refresh_token": rt,
        "client_id": CLIENT_ID,
        "scope": " ".join(scopes),
    }).encode()
    req = urllib.request.Request(TOKEN_URL, data=body,
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            tok = json.load(resp)
    except urllib.error.HTTPError as exc:
        raise UsageError(f"token refresh неуспешен: HTTP {exc.code}") from exc
    except urllib.error.URLError as exc:
        raise UsageError(f"token refresh мрежова грешка: {exc.reason}") from exc
    except (http.client.HTTPException, OSError) as exc:
        # RemoteDisconnected и подобни: urllib НЕ ги увива в URLError при getresponse()
        # -> ако не ги хванем, unhandled exception събаря run.py loop-а.
        raise UsageError(f"token refresh мрежова грешка: {type(exc).__name__}: {exc}") from exc

    oauth["accessToken"] = tok["access_token"]
    oauth["refreshToken"] = tok.get("refresh_token", rt)
    oauth["expiresAt"] = int(time.time() * 1000) + int(tok.get("expires_in", 0)) * 1000
    if tok.get("scope"):
        oauth["scopes"] = tok["scope"].split(" ")
    cred["claudeAiOauth"] = oauth
    # атомарен запис -> без риск от corrupt при паралелен Claude Code refresh
    tmp = CREDENTIALS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cred, f)
    os.replace(tmp, CREDENTIALS_PATH)
    return oauth["accessToken"]


def refresh_or_adopt(stale: str) -> str:
    """Свеж access token: от refresh, или осиновен от диска ако друг ни е изпреварил.

    Claude Code и този loop делят едни credentials, а refresh token-ът е one-shot
    (сървърът го ротира). Който викне втори, получава 403 — но първият вече е
    записал свеж accessToken на диска. Без това standalone loop-ът умираше на
    "token refresh неуспешен: HTTP 403" и екранът висеше, докато не пуснеш
    Claude Code да се пре-логне.
    """
    try:
        return refresh_token()
    except UsageError:
        # другият процес пише credentials атомарно, но може да е насред refresh-а
        for pause in (0, 2):
            if pause:
                time.sleep(pause)
            try:
                fresh = (_read_creds().get("claudeAiOauth") or {}).get("accessToken")
            except UsageError:
                fresh = None
            if fresh and fresh != stale:
                return fresh
        raise


def _parse_window(obj: Optional[dict]) -> UsageWindow:
    obj = obj or {}
    util = obj.get("utilization")
    resets = obj.get("resets_at")
    dt = None
    if resets:
        try:
            dt = datetime.fromisoformat(resets.replace("Z", "+00:00"))
        except ValueError:
            dt = None
    if dt is not None and dt.tzinfo is None:
        # без offset -> UTC: naive срещу aware сравнение (expire_windows в loop-а, извън
        # try) е TypeError, който сваля процеса при всеки рестарт
        dt = dt.replace(tzinfo=timezone.utc)
    return UsageWindow(utilization=float(util) if util is not None else 0.0, resets_at=dt)


def _get_json(url: str, token: str) -> dict:
    req = urllib.request.Request(
        url,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "anthropic-beta": OAUTH_BETA,
            "User-Agent": USER_AGENT,
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)


def _get_usage(token: str) -> dict:
    return _get_json(USAGE_URL, token)


def _token_key(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# (sha256 на token-а, account uuid) от последния УСПЕШЕН lookup. Token-ът не сменя
# акаунта си -> същият token = същият акаунт, без нова заявка. Профилът се пита
# само когато token-ът е друг (refresh/login), не на всеки цикъл. Само в паметта.
_account_memo: Optional[tuple[str, str]] = None
# (sha256 на token-а, monotonic) на последния ПРОВАЛЕН lookup. При постоянен 403/429
# от profile иначе всеки успешен /usage fetch вика и profile — двойни заявки към
# bucket-а, който се дели с Claude Code UI-то, плюс до 15 s timeout на цикъл.
_account_fail: Optional[tuple[str, float]] = None
PROFILE_RETRY_SEC = 600  # провален lookup за същия token -> пак най-рано след 10 мин


def _account_of(token: str) -> str:
    """account uuid на ТОЗИ token; "" при грешка (fail-soft — числата са валидни).

    Никога не връща UUID от предишен token: при неуспех е „неизвестен“. Същият
    token се пита пак най-рано след PROFILE_RETRY_SEC; нов token — веднага.
    Отговор с неочаквана форма (масив, `account` низ, `uuid` число) е неуспех,
    не exception — иначе AttributeError минава покрай `except UsageError` в run.py
    и събаря loop-а.
    """
    global _account_memo, _account_fail
    key = _token_key(token)
    if _account_memo and _account_memo[0] == key:
        return _account_memo[1]
    if (_account_fail and _account_fail[0] == key
            and time.monotonic() - _account_fail[1] < PROFILE_RETRY_SEC):
        return ""
    try:
        data = _get_json(PROFILE_URL, token)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError):
        data = None  # HTTPError е URLError; ValueError = счупен JSON
    acc = data.get("account") if isinstance(data, dict) else None
    uuid = acc.get("uuid") if isinstance(acc, dict) else None
    if isinstance(uuid, str) and uuid:
        _account_memo = (key, uuid)
        _account_fail = None
        return uuid
    _account_fail = (key, time.monotonic())
    return ""


def account_status(token_uuid: str, active_uuid: str) -> str:
    """'match' / 'mismatch' / 'unknown' — акаунтът на числата срещу активния в Claude Code.

    Липса на която и да е страна е 'unknown', никога 'match'.
    """
    if not token_uuid or not active_uuid:
        return "unknown"
    return "match" if token_uuid == active_uuid else "mismatch"


# sha256 на token-а, с който е дошъл последният УСПЕШЕН fetch. Само в паметта — на
# диска не отива. None след старт: числата от disk кеша не можем да вържем към
# текущия token, докато не мине свеж fetch.
_numbers_token: Optional[str] = None
# status-ът, записан последно в кеша от sync_cache (за да пишем само при промяна)
_written_status: Optional[str] = None


def current_status(u: Usage, active_uuid: str) -> str:
    """status на числата в `u` към СЕГА, не към момента на fetch-а.

    Token-ът в credentials е друг от този на числата (login, refresh, или още
    няма свеж fetch след старт) -> 'unknown': не знаем дали числата са на новия
    акаунт. Иначе — сверка на акаунта на числата с активния.
    """
    try:
        key = _token_key(_read_token())
    except UsageError:
        return "unknown"
    if _numbers_token is None or key != _numbers_token:
        return "unknown"
    return account_status(u.account_uuid, active_uuid)


def sync_cache(u: Usage, active_uuid: str, fresh: bool) -> None:
    """Пише кеша след свеж fetch, а иначе — само ако status-ът се е сменил.

    Вика се на ВСЕКИ цикъл, вкл. по време на 429 backoff (до ~30 мин): без това
    смяна на login насред изчакването оставяше на диска стария `status: match`
    за числа от предишния акаунт.
    """
    global _written_status
    status = current_status(u, active_uuid)
    if (fresh or status != _written_status) and save_cache(u, status=status):
        _written_status = status


def fetch_usage() -> Usage:
    """Дърпа реалните rate-limit данни (без кеш). На 401 → refresh → retry."""
    stale = token = _read_token()
    try:
        data = _get_usage(stale)
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            token = refresh_or_adopt(stale)  # изтекъл -> подновяваме/осиновяваме
            try:
                data = _get_usage(token)
            except urllib.error.HTTPError as exc2:
                raise UsageError(f"HTTP {exc2.code} от /api/oauth/usage (след refresh)") from exc2
            except urllib.error.URLError as exc2:
                raise UsageError(f"мрежова грешка (след refresh): {exc2.reason}") from exc2
            except (http.client.HTTPException, OSError) as exc2:
                raise UsageError(f"мрежова грешка (след refresh): {type(exc2).__name__}: {exc2}") from exc2
        elif exc.code == 429:
            try:
                ra = int(exc.headers.get("Retry-After") or 0)
            except (TypeError, ValueError):
                ra = 0
            raise UsageError("HTTP 429 от /api/oauth/usage",
                             retry_after=ra) from exc
        else:
            raise UsageError(f"HTTP {exc.code} от /api/oauth/usage") from exc
    except urllib.error.URLError as exc:
        raise UsageError(f"мрежова грешка: {exc.reason}") from exc
    except (http.client.HTTPException, OSError) as exc:
        # RemoteDisconnected и подобни: unwrapped от urllib -> ако не ги хванем,
        # unhandled exception събаря run.py loop-а (реален crash днес след ~5 min).
        raise UsageError(f"мрежова грешка: {type(exc).__name__}: {exc}") from exc

    # идентичността от СЪЩИЯ token, с който дойдоха числата — не от profile кеша,
    # който се пре-дърпва по друг такт и може да е от предишен login
    global _numbers_token
    _numbers_token = _token_key(token)
    now = datetime.now(timezone.utc)
    account = _account_of(token)
    return Usage(
        five_hour=_parse_window(data.get("five_hour")),
        seven_day=_parse_window(data.get("seven_day")),
        generated_at=now,
        account_uuid=account,
        account_checked_at=now if account else None,
    )


def _creds_id() -> str:
    """Отпечатък на credentials файла, от чийто token са числата в кеша.

    Хеш, не пътят — в кеша не отива локален път. load_cache хвърля кеш от друг
    файл: uuid проверката сама не стига, защото референцията (.claude.json) пада на
    глобалния ~/.claude.json, ако config dir-ът на избрания файл няма oauthAccount,
    и тогава „активният“ е служебният, а кешът с неговите % минава под личния профил.
    """
    norm = os.path.normcase(os.path.abspath(CREDENTIALS_PATH))
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:16]


def save_cache(u: Usage, active_uuid: str = "", status: Optional[str] = None) -> bool:
    """Персистира fetch-а на диска (атомарно). Fail-soft — кешът е bonus.

    `account` е за външните консуматори: uuid на token-а на числата + статус срещу
    `active_uuid` (oauthAccount от ~/.claude.json). `status` идва наготово от
    sync_cache (той знае и дали token-ът се е сменил). True = записано.
    """
    def _win(w: UsageWindow) -> dict:
        return {"utilization": w.utilization,
                "resets_at": w.resets_at.isoformat() if w.resets_at else None}
    checked = u.account_checked_at if u.account_uuid else None
    data = {"five_hour": _win(u.five_hour), "seven_day": _win(u.seven_day),
            "generated_at": u.generated_at.isoformat(),
            "credentials": _creds_id(),
            "account": {"uuid": u.account_uuid or None,
                        "checked_at": checked.isoformat() if checked else None,
                        "status": status or account_status(u.account_uuid, active_uuid)}}
    try:
        os.makedirs(os.path.dirname(CACHE_PATH), exist_ok=True)
        tmp = CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        os.replace(tmp, CACHE_PATH)
    except OSError:
        return False
    return True


def _expired_to_zero(w: UsageWindow, now: datetime) -> UsageWindow:
    if w.resets_at and w.resets_at < now:
        return UsageWindow(utilization=0.0, resets_at=None)
    return w


def expire_windows(u: Usage, now: datetime) -> Usage:
    """Нулира прозорците с минал reset, както load_cache, но за кеша в паметта.

    Без fetch (пауза без буден дисплей, 429 с Retry-After до час) кешът се рисува с
    часове: 96% на 5h след reset-а би палил аларма с „reset 0m“. Нищо изтекло → същият
    обект.
    """
    five, week = _expired_to_zero(u.five_hour, now), _expired_to_zero(u.seven_day, now)
    if five is u.five_hour and week is u.seven_day:
        return u
    return replace(u, five_hour=five, seven_day=week)


def load_cache(active_uuid: str = "") -> Optional[Usage]:
    """Последният persist-нат fetch; None при липсващ/счупен/стар кеш.

    Прозорец с отминал resets_at се нулира — лимитът реално се е reset-нал,
    старият % би лъгал (особено 5h при кеш отпреди часове).

    `active_uuid` = акаунтът от config dir-а на credentials-а (локално, без мрежа:
    profile_client.active_account()). Кеш с друг account.uuid се хвърля — след смяна
    на акаунта процентите на стария не бива да се показват. Неизвестна страна
    (кеш без uuid или празен active_uuid) -> кешът се пази.
    Кеш от друг credentials файл (_creds_id) се хвърля винаги; стар кеш без това
    поле минава само през uuid проверката.
    """
    try:
        with open(CACHE_PATH, encoding="utf-8") as f:
            data = json.load(f)
        gen = datetime.fromisoformat(data["generated_at"])
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return None
    src = data.get("credentials")
    if src and src != _creds_id():
        return None
    now = datetime.now(timezone.utc)
    if (now - gen).total_seconds() > CACHE_MAX_AGE:
        return None

    def _win(obj) -> UsageWindow:
        return _expired_to_zero(_parse_window(obj), now)

    acc = data.get("account")
    if not isinstance(acc, dict):
        acc = {}  # стар кеш без account -> неизвестен
    try:
        checked = (datetime.fromisoformat(acc["checked_at"])
                   if acc.get("uuid") and acc.get("checked_at") else None)
    except (TypeError, ValueError):
        checked = None
    cached_uuid = acc.get("uuid") or ""
    if active_uuid and cached_uuid and cached_uuid != active_uuid:
        return None
    return Usage(five_hour=_win(data.get("five_hour")),
                 seven_day=_win(data.get("seven_day")),
                 generated_at=gen,
                 account_uuid=(acc.get("uuid") or "") if checked else "",
                 account_checked_at=checked)


def _fmt_delta(td) -> str:
    """timedelta -> '4h44m' или '5d 12h' за по-дълги."""
    if td is None:
        return "--"
    secs = max(0, int(td.total_seconds()))
    d, rem = divmod(secs, 86400)
    h, rem = divmod(rem, 3600)
    m, _ = divmod(rem, 60)
    if d:
        return f"{d}d {h}h"
    return f"{h}h{m:02d}m"


if __name__ == "__main__":
    import sys
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    try:
        u = fetch_usage()
    except UsageError as exc:
        print(f"[usage] ГРЕШКА: {exc}", file=sys.stderr)
        sys.exit(1)
    print("=== Claude /usage (реално) ===")
    print(f"5h:   {u.five_hour.utilization:>3.0f}%   resets in {_fmt_delta(u.five_hour.remaining())}")
    print(f"week: {u.seven_day.utilization:>3.0f}%   resets in {_fmt_delta(u.seven_day.remaining())}")
