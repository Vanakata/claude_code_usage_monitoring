# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Показва Claude `/usage` (5h + weekly %) на Turing Smart Screen Rev A (USB serial, 480×320) и/или GeekMagic SmallTV Ultra (240×240, WiFi). README.md покрива hardware + setup — не дублирай тук.

## Команди

```powershell
# Setup (clone driver lib + venv + deps), idempotent
powershell -ExecutionPolicy Bypass -File setup.ps1

# Refresh loop — target идва от $env:CLAUDE_USAGE_TARGET (turing|smalltv|both)
.\.venv\Scripts\python.exe run.py

# Един кадър за debug (без loop)
.\.venv\Scripts\python.exe display.py          # Turing
.\.venv\Scripts\python.exe display_smalltv.py  # SmallTV

# Data layer-и самостоятелно (stdout, без display)
.\.venv\Scripts\python.exe usage_client.py     # /api/oauth/usage
.\.venv\Scripts\python.exe ccusage_client.py
.\.venv\Scripts\python.exe profile_client.py   # email/org
.\.venv\Scripts\python.exe waiting_client.py   # чакащите сесии от devBook (и под прага)

# Layout preview без хардуер
.\.venv\Scripts\python.exe tools\preview_layout.py
.\.venv\Scripts\python.exe tools\preview_smalltv.py   # 240×240 dash, двете теми -> work/smalltv-preview/
```

Unit тестове (stdlib `unittest`, без pytest): `.\.venv\Scripts\python.exe -m unittest`. Няма linter. Layout-ът се верифицира през `display*.py` или `preview_layout.py`.

## Env vars

| Var | Default | За какво |
|---|---|---|
| `CLAUDE_USAGE_TARGET` | `turing` | `turing` / `smalltv` / `both` |
| `CLAUDE_USAGE_INTERVAL` | `15` | сек. между refresh-ите (`/usage` API-то отделно — `CLAUDE_USAGE_API_INTERVAL`, 60) |
| `CLAUDE_USAGE_COM_PORT` | `AUTO` | override; AUTO търси VID/PID `1A86:5722` |
| `CLAUDE_USAGE_BRIGHTNESS` | `15` | 0–255 (Turing) |
| `CLAUDE_USAGE_SMALLTV_IP` | _(auto)_ | Празно → auto-discovery по мрежата (`/set`=='FAIL' probe, кеш в `work/smalltv_ip.txt`). Задай ръчно само за да прескочиш scan-а. |
| `CLAUDE_USAGE_SMALLTV_MODE` | `dash` | `dash` (Turing стил, уеднаквен с Turing) / `lenti` / `rings` |
| `CLAUDE_USAGE_SMALLTV_BRIGHTNESS` | `10` | −10..100 (SmallTV `/set?brt=`) |
| `CLAUDE_USAGE_IDLE_MIN` | `30` | screensaver (и двата дисплея): след N мин без активност в Claude Code сесия (CLI или Desktop, вкл. subagent-и и workflow-и; по timestamp на записите) |
| `CLAUDE_USAGE_SAVER_MIN` | `30` | колко минути screensaver-ът е анимация (гъбите) преди черното; `0` = направо черно |
| `CLAUDE_USAGE_SMALLTV_SLEEP_BRIGHTNESS` | `-10` | яркост на SmallTV в screensaver (черен кадър + тази яркост) |
| `CLAUDE_USAGE_THEME` | `auto` | `light` / `dark` / `auto` (светла, докато слънцето е над хоризонта) |
| `CLAUDE_USAGE_LAT` / `_LON` | `42.70` / `23.32` | локация за auto theme (София; изток +) |
| `CLAUDE_USAGE_ALARM_PCT` | `95` | праг за червена аларма + рамка |
| `CLAUDE_USAGE_CTX_WARN` | _(hook)_ | жълт CTX + чертичката. Празно → където проговаря context-budget-watch hook-ът: `CLAUDE_HANDOFF_WARN_TOKENS` (env блокът на `~/.claude/settings.json`, после процесният env — task-ът не получава env блока на Claude Code) > калибрацията > 150K. Чете се при старт; `python session_client.py` печата стойността и източника. |
| `CLAUDE_USAGE_CTX_LIMIT` | _(модела)_ | червен CTX + 100% на дъгата. Празно → където Claude Code компактира сесията: auto-compact прозорецът на модела ѝ − 33K. Прозорецът: `CLAUDE_CODE_AUTO_COMPACT_WINDOW` > `modelSettings.<модел>.autoCompactWindow` (`/autocompact`) > `autoCompactWindow` > auto 400K, с таван контекста на модела (1M или 200K); изключена компакция → контекстът. Не се виждат `--autocompact` и project/managed settings. Чете се веднъж на модел; CLI-ят печата и него. |
| `CLAUDE_USAGE_SETTLE` | `4` | сек. чакане след replug (MCU boot) |
| `CLAUDE_USAGE_CREDENTIALS` | _(auto)_ | пълен път до `.credentials.json`. Празно → `~/.claude-personal/.credentials.json` ако съществува, иначе `~/.claude/.credentials.json` |
| `CLAUDE_USAGE_DEVBOOK_URL` | `http://127.0.0.1:5217` | devBook за екрана с чакащите сесии (само Turing) |
| `CLAUDE_USAGE_WAIT_ENTER_SEC` | `10` | сесия влиза в екрана с чакащите след толкова секунди чакане (бързо одобрение е waiting→busy за 1–2 s) |

## Архитектура

```
data layer            render layer         transport layer
─────────────         ────────────         ─────────────────
usage_client    ─┐                         display.py (Turing serial, COM)
ccusage_client  ─┼─► render.py     ─►      display_smalltv.py (HTTP push)
profile_client  ─┘                                ▲
                                                  │
                       run.py — един loop, едно /usage викане,
                       подава snapshot-а на всеки driver (both = 2-та)
```

Ключови инварианти:

- **`run.py` диспечер.** Построява списък от driver-и (`TuringDriver` / `SmallTvDriver`) според `CLAUDE_USAGE_TARGET`. Дърпа `fetch_usage()` + `fetch_snapshot()` **веднъж** и подава на всеки. `both` НЕ удвоява rate-limit-а към `/api/oauth/usage`. Всеки driver е изолиран — единият падне (мрежа/serial), другият продължава. `/usage` endpoint-ът 429-ва често (дели bucket с Claude Code UI-то): последният добър fetch се persist-ва в `work/usage_cache.json` (зарежда се при старт → без `--` след рестарт; прозорци с отминал `resets_at` се нулират, кеш >12h се хвърля), а на 429 fetch-ът backoff-ва ×2 по `API_INTERVAL` (cap 30× ≈ 30 мин) или по `Retry-After`, ако е по-дълъг, докато рендерът върви с кеша. Fetch-ът върви **само докато има дисплей и екранът е буден** (`run._shows_usage`). Чакаща сесия буди Turing-а и от screensaver-а, но gate-а не отваря: одобрение и отговор нямат таван, а оставени вечерта биха дърпали общия bucket цяла нощ. Алармата в header-а на екрана с чакащите е от кеша (решение на Иван, 14.12). „Няма дисплей“ = последният tick не го е намерил (Turing: няма/зает порт; SmallTV: `connect()` вдига `SmallTvError`). Serial/render drop не се брои, защото следващият tick го вдига. Screensaver/черно → пауза, при събуждане дърпа веднага, ако backoff-ът е изтекъл. Смяната се логва (`[run] usage: дърпам …` / `пауза …`). Причина: monitor на друга машина със същия CLI login дърпа същия акаунт, а на 14.12 endpoint-ът почна да връща `Retry-After` до час. Кешът в паметта нулира прозорците с минал reset на всеки цикъл (`uc.expire_windows`), не само при зареждане.
- **Watchdog на итерацията (`WATCHDOG_SEC` = `INTERVAL` + 10 мин).** Жив, но висящ процес е най-лошият случай: task-ът е `IgnoreNew` и 10-минутният trigger не го подменя, а екранът замръзва на последния кадър за часове. `faulthandler.dump_traceback_later(exit=True)` се re-arm-ва в началото на всяка итерация; ако не е свършила навреме, stack-ът на всички нишки отива в `run.log` (ред `Timeout (…)!`, без timestamp) и процесът излиза с код 1, а trigger-ът го вдига. **Изисква 10-минутния trigger** — task, регистриран от стар `install_autostart.ps1`, има само `LogonTrigger` (`schtasks /query /tn ClaudeUsageDisplay /xml`) → пусни installer-а пак **с изричен `-Target`** (`turing` на лаптопа, `smalltv` на VANAKATADESKTOP). Default-ът е `smalltv` без elevation и бие hostname switch-а в `start.cmd`.
- **Autostart без прозорец.** Task-ът пуска `conhost --headless cmd /c tools\start.cmd <target>` с WorkingDirectory = repo root. Видимият console прозорец се затваряше по погрешка и убиваше loop-а (`0xC000013A`) без ред в лога. conhost живее до **последния** закачен към конзолата процес → всеки child, който може да надживее python-а, тръгва с `CREATE_NO_WINDOW` (ccusage: ако python бъде убит, докато ccusage върви, node остава и иначе държи task-а `Running`, а IgnoreNew глътва рестарта). ccusage се вика през `Popen` + `communicate(timeout=30)`, на timeout `taskkill /T /F` на цялото дърво + 5 s drain — **не** `subprocess.run(timeout=)`: той на Windows убива само cmd.exe и чака pipe-овете на node внука без таван, т.е. докато node сам свърши (едно извикване висеше 112 s). conhost не предава exit code-а (`Last Result` винаги 0), затова `start.cmd` пише `[start] run.py излезе с код N`. Рестарт/спиране: `tools\restart.ps1 [-Stop]` — `Stop-ScheduledTask` убива само conhost и оставя python-а.
- **Диагноза на замръзнал екран:** `grep -nE "Timeout \(|\[start\]" work/run.log work/run.log.1` (рестартът може да е завъртял лога) + `(Get-ScheduledTask ClaudeUsageDisplay).State`. `[start] … код N` = процесът е умрял: 1 = watchdog/traceback, 0 = Ctrl+C (хванат), -1 = `Stop-Process`/`restart.ps1`, 9009 = липсва venv python. Ако след `[start]` реда task-ът е още `Running`, нещо държи конзолата му. Ако няма нито един от двата реда, а логът стои: или python виси и още не е минал `WATCHDOG_SEC`, или cmd е убит заедно с него. Провери дали има процес на нашия `run.py`. Капан: ако python излезе с `0xC000013A`, cmd пита `Terminate batch job (Y/N)?`, в headless конзола никой не отговаря и task-ът виси `Running` без `[start]` ред.
- **SES = цената на показаната CTX сесия по API цени** (`ccusage session --id <sid>` → `totalCost`; `costUSD` на редовете е винаги 0.0). `--id` вече брои subagent-ите и workflow агентите. `run._attach_session_cost` я закача на snapshot-а през `SessionCostCache` (само ако има Turing driver — SmallTV не показва суми): ключ е session id + най-новият mtime на транскрипта и на `subagents/**/agent-*.jsonl` (subagent харчи, без да пипа главния), активна сесия вика ccusage най-много веднъж на `SESSION_COST_REFRESH_SEC` (60 s; заявката е ~2.5 s при тик от 15 s), а кешът помни последните 8 сесии, защото показваната се сменя между паралелните. Сверка с лентата на session-cost плъгина: `ses <tokens> · $<cost>` в `[run]` реда.
- **`render.py` е чист рендер** — без I/O. Един `render_dashboard(usage, snap, w, h)` обслужва и 480×320 (Turing), и 240×240 (SmallTV); branchва се вътре по `big = w >= 400`. Промени в layout/цветове/threshold-и → тук. SmallTV изгледът е по `CLAUDE_USAGE_SMALLTV_MODE`: `dash` (default; small branch-ът на `render_dashboard`: Turing layout-ът свит до 240×240, същите calm/focus layout-и, тема и hysteresis; `pick_focus_mode` state-ът е в `display_smalltv._focus_mode`), `lenti` (terminal ленти), `rings` (`render_smalltv`, стар 5H/WK). Акаунтът е един и същ ред на двата дисплея (`render.account_line`) — на Turing в header-а, в `dash` на най-долния ред (`_small_account`), винаги: статусът `account` (`uc.current_status`, като в кеша) идва от `pc.numbers_status`, render-ът не прави I/O; разминаване = червено „!“, `unknown`/без profile = кехлибарено „?“. На Turing смяната му е пълен redraw. Small фонът е без Bayer dither (JPEG-ът го разваля). ETA и CTX hint-ът са общи за big/small (`_eta_line`, `_ctx_hint`). SmallTV **не показва суми** по дизайн (затова `SmallTvDriver.shows_session_cost = False` и няма SES/cost/`≥$`), нито анимации (JPEG във flash-а). PACE картата там е чертичка на изтеклото време по 5H/WK пръстена + прогноза след reset countdown-а (`_pace_forecast`, общ с Turing). Геометрията е в `SMALL_RING_GEOM`.
- **`display.py` patch-ва драйвер либ-а на runtime:**
  1. `LcdCommRevA.openSerial` — оригиналът прави `os._exit(0)` при липсващ/зает порт (нехванаем kill с код 0 → Task Scheduler не рестартира). Patch-нат → `raise SerialException` → `run.py` reconnect.
  2. `WriteLine` (`_resilient_write_line`) — при serial срив насред bitmap вдига `_needs_reinit`; `run.py` го вижда и прави чист HELLO-resync + Clear + orientation на следващия тик, иначе кадърът е разместен в portrait.
  3. `write_timeout=SERIAL_WRITE_TIMEOUT` (5 s) — с `rtscts=True` задържан CTS иначе блокира процеса завинаги. `SerialTimeoutException` изхвърча от `_resilient_write_line` без reopen -> `run.py` drop + reconnect на следващия тик.
  Рендира **инкрементално** — пълен кадър само при connect / смяна на ден / тема / аларма / email / модел / **focus mode** (calm↔5h/wk/ctx); иначе само зоните в `render_mod.BIG_DYN_REGIONS[mode]`.
  **Анимация на пръстените** (само Turing): `lcd._dash_frame` е огледало на екрана; `push_ring_delta` праща само dirty rect-овете на пръстен (анулус + център, маска до r+`_MASK_PAD`). Sweep (6×250 ms) при влизане във focus / скок ≥10% в същата сесия — синхронно в `render()`. Pulse на върха на CTX дъгата (над `CTX_WARN` и расте) — фазите ги рисува `display.animate()`, който `run._idle_until` вика между тиковете вместо `sleep`. Без threads. Preview без хардуер: `tools\preview_anim.py`.
- **Чакащите сесии (`waiting_client.py`, само Turing)** — докато поне една Claude сесия чака теб, целият екран е тях (`render.render_waiting`), а бюджетът се връща на първия тик без чакаща. Източникът е devBook (`GET /api/sessions`, без собствено четене на файловете на Claude), веднъж на тик и само ако има driver с `shows_waiting`. „Чака“ = `state == "waiting"` с `wait` approval / answer / action (решение на Иван, 14.12: `wait: null` е отворен `/config`/`/model` панел и не се брои), не „твой ход“, и то от поне `WAIT_ENTER_SEC` по `statusUpdatedAt`. Action (спрял, неотворен Desktop turn) — най-много 2 часа (`ACTION_MAX_SEC`, решение на Иван, 14.12), броено от `turn.endedAt` (`lastTurnEdgeAt` на Desktop); одобрение и отговор са без таван. Редът е като на клавиша на devBook „следващата, която ме чака“: approval → answer → action, в рамките на вида най-старата първа; първата е картата горе. devBook спрян/счупен → `[]`, бюджетът, и ред в лога само при смяната (`run._WaitingFeed`). Connect-ът има собствен таван 0.5 s (`CONNECT_SEC`), отговорът — 2 s: Windows казва „refused“ за затворен loopback порт чак след ~2 s, а devBook обикновено е спрян. `http.client`, не urllib — без proxy. Default-ът е `127.0.0.1`, не `localhost`: devBook слуша само IPv4, а `localhost` първо пробва `::1`. Чакаща сесия буди екрана и от SAVER, и от OFF (`phase = AWAKE`, без `_screen_phase`). Алармата остава: червен header с пробитите прозорци + рамката. `display.render_waiting`: пълен кадър при влизане, после `dirty_tiles`; гаси pulse-а и сваля `_dash_base`, за да е пълен кадърът при връщане (focus режимът отдолу се пази). Превю: `tools\preview_layout.py` → `work/bg-previews/waiting-{dark,light}.png`.
- **Screensaver (`screensaver.py`)** — `run._screen_phase`: AWAKE → след `IDLE_MIN` SAVER (анимация) → след още `SAVER_MIN` OFF (черно, както преди). Сцените са Canva тапети (гъбите) в `assets/screensaver/*.jpg`, 720×480, внасят се с `tools\import_screensaver.py`. Папката е **gitignored**: repo-то е public, а картинките са лични. Няма ли сцени, SAVER се прескача. Кадърът е чиста функция на `t` (дишане + crossfade + спори). **Turing:** `display.saver_step` през `animate()` между тиковете, на 0.2 s, само променените 32px плочки (`dirty_tiles`). **SmallTV:** един зациклен GIF на заспиване (`display_smalltv.screen_saver`), а ESP-то го върти само. Сцените се редуват при всяко заспиване. Flash-ът там е почти пълен с user pics (на живо 114 KB свободни), а upload, който не се побира, връща OK и записва **0 KB файл**. Затова GIF-ът е delta кадри (неподвижна гъба, общ palette, прозрачни непроменени пиксели, ~80 KB). Преди upload има проверка на `/space.json`, след него на размера в `/filelist`. При неуспех е черно без retry, а GIF-ът се трие при излизане от анимацията. Превю: `tools\preview_screensaver.py`.
- **`display_smalltv.py`** — JPEG (не PNG!) → multipart POST на `/doUpload?dir=/image/` с фиксирано име `dashboard.jpg` (презапис, не трупане на flash) → `GET /set?img=...`. При `connect()`: първо `resolve_ip()` (env override → текущ/кеширан ако `/set`=='FAIL' → мрежов /24 scan → default), после cleanup на наши файлове (НЕ user pics) + `theme=3` (Photo Album) + `i_i=3600&autoplay=0` (без авто-ротация) + `brt=<N>` (яркост, default 10). Brightness endpoint-ът е `/set?brt=N`, N: −10..100. **IP auto-discovery** маха ръчното въвеждане — reconnect след `SmallTvError` пак минава през `resolve_ip()`, тъй че DHCP смяна на адреса се самооправя.
- **`turing-smart-screen-python/`** е external dep — clone-ва се при setup, **не** е committed (`.gitignore`). Patch-вай на runtime от `display.py`, не вътре в clone-а.

## Reverse-engineered endpoints (крехки)

Извлечени от Claude Code `extension.js` v2.1.183. Може да се счупят при ъпдейт — третирай fail-soft.

| Endpoint | За какво |
|---|---|
| `GET /api/oauth/usage` (api.anthropic.com) | реалните 5h + weekly % + reset |
| `GET /api/oauth/profile` (api.anthropic.com) | email + org name (header overlay) |
| `POST /v1/oauth/token` (platform.claude.com) | refresh при 401 (`client_id` в `usage_client.py`) |

Headers и за двата GET-а: `Authorization: Bearer <oauth>`, `anthropic-beta: oauth-2025-04-20`. Token се чете от `~/.claude/.credentials.json` → `claudeAiOauth.accessToken`. **На 401 автоматичен refresh → retry**; credentials се пишат атомарно (`.tmp` + `os.replace`), за да не corrupt-нат при паралелен Claude Code refresh.

**Кой акаунт се показва** = акаунтът на token-а в избрания `.credentials.json` (`usage_client.resolve_credentials_path`: env `CLAUDE_USAGE_CREDENTIALS` > `~/.claude-personal/` ако съществува > `~/.claude/`; изборът се логва веднъж при старт като `[usage] credentials: <път>`, 401-refresh пише обратно в СЪЩИЯ файл). Така дисплеят може да следва личния Pro акаунт, докато основният CLI е логнат на служебния. Референцията за сверка е `<dir на credentials>/.claude.json` → `oauthAccount`, ако го има, иначе `~/.claude.json` (`profile_client.resolve_claude_json_path`; той е само кеш за UI). `profile_client` ги сверява по account UUID: при разминаване логва `[profile] ВНИМАНИЕ` и email-ът на екрана излиза червен с `!`. Оправя се с `/login`. `load_cache()` хвърля диск кеша, ако `account.uuid` в него ≠ активния акаунт (локално, без мрежа; празен uuid от която и да е страна → кешът се пази), за да не се показват % на предишен акаунт след смяна. Хвърля го и ако е писан от друг credentials файл (поле `credentials` = хеш на пътя; стар кеш без полето минава само през uuid проверката) — при fallback на референцията към глобалния `~/.claude.json` uuid проверката сама пуска кеша на служебния под личния профил.

## Hardware уловки

- **TURMO.exe** (Turing vendor app) auto-start-ва и държи COM5 ексклузивно като **protected процес**. Иска elevated `taskkill /F /IM TURMO.exe` — `Stop-Process` няма ефект. Затова autostart task-ът ходи с **Highest privileges**.
- Stream Dock AJAZZ vendor app също claim-ва CH340 порта (същия проблем).
- След replug CH340 bridge е готов преди MCU-то → `connect()` retry-ва `InitializeComm` (HELLO) до 10 пъти със 2 сек. пауза. Без resync байтовете се разместват → кадърът излиза размазан в portrait.
- **SmallTV е last-write-wins** — ако друг PC също push-ва към същия IP, картините се сменят. И двата хоста на една локална мрежа = задължително. Refresh ≥ 60s (flash износване).

## Стил

Глобалните инструкции в `~/.claude/CLAUDE.md` важат (БГ език, термини на EN, бро-стил). Коментарите в кода и git history-то са на български — продължавай в същия стил при редакция.
