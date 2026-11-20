# Design tokens — Claude Usage dashboard (v2 draft)

Source of truth: `render.py` (`_PALETTES`, `_apply_theme`). Тази таблица е
човекочетимото огледало — при разминаване кодът печели.

## Палитра

„Midnight glow" (`_PALETTES`), от 2026-11-20.

| Role | Key → global | Dark | Light |
|---|---|---|---|
| Background gradient top | `bg_top` → `DB_BG` | `#0D1120` | `#F6F7FD` |
| Background gradient bottom | `bg_bottom` | `#070912` | `#E2E7F6` |
| Halo behind rings | `glow` / `glow_alpha` | `#2C3E78` / 0.7 | `#FFFFFF` / 0.9 |
| Header band | `hdr` → `NAVY` | `#12172A` | `#E8ECFA` |
| Card fill | `card` → `CARD` | `#151B2F` | `#FFFFFF` |
| Card border | `border` → `CARD_BORDER` | `#242E50` | `#D8DEF0` |
| Divider | `divider` → `DIVIDER` | `#1E2642` | `#D6DCEE` |
| Text primary / on header | `txt` → `TXT`, `HEADER_TXT` | `#E4EAF8` | `#1C2242` |
| Text secondary | `muted` → `MUTED` | `#8490B4` | `#707998` |
| Track (ring/bar empty) | `track` → `RING_TRACK` | `#212946` | `#DEE3F3` |
| Accent / model / logo dot | `accent` → `ACCENT` | `#A490FF` | `#6C56D6` |
| Ring low / safe | `teal` → `TEAL` | `#54D4C8` | `#1696A8` |
| Warn | `amber` → `DB_AMBER` | `#F7BC54` | `#E49426` |
| Critical / alarm | `red` → `DB_RED` | `#F06670` | `#DC4E5C` |

Фонът се dither-ва до RGB565 (Bayer 4×4) в `_background` — Turing-ът отрязва до
565 без dithering и плавният тъмен градиент иначе излиза на ивици.

## Threshold-и (state color mapping)

| Метрика | safe (teal) | warn (amber) | critical (red) |
|---|---|---|---|
| Rate limit ринг (`_ring_color`) | < 70% | 70–90% | ≥ 90% |
| CTX (`session_client`) | < 60K | 60K–100K | ≥ 100K |
| Alarm (`ALARM_PCT`) | — | — | 5H или WK ≥ 95% |

CTX статус-думи: safe → `HEADROOM`, warn → `WRAP UP SOON`, critical →
`RESTART NOW` / `RESTART SESSION` badge.

## Typography (Roboto Mono — bundled)

| Role | Font | Size | Къде |
|---|---|---|---|
| CTX hero | Bold | 40 | дясна карта, context tokens |
| Metric primary | Bold | 30 | TODAY $, ambient CTX 46 |
| Ring % | Bold | 19 (Turing) / 28 (SmallTV) | център на ринг |
| Header title | Bold | 16 | "CLAUDE USAGE" (Turing) |
| Model badge | Bold | 15 | header center/right (Turing) |
| Section label | Regular | 12 | "TODAY", "CTX" |
| Metric secondary | Bold | 14 | burn/proj/week стойности |
| Row label | Regular | 13 | burn/proj/week етикети |
| Status word / badge | Bold | 12 | CTX статус лента |
| Timestamp / meta | Regular | 11 | "Opus 4.8 · live", remaining |

> Втори шрифт (Inter за числата) — **не** въведен в тоя draft. Roboto Mono държи
> моноширинните цифри стабилни между refresh-ите (важно за incremental paint —
> числото не мърда). Ако искаш по-плътен hero, кажи и пробвам Inter само за CTX/TODAY.

## Spacing / geometry

| Token | Стойност |
|---|---|
| Card padding (inner) | 16px |
| Card radius | 12px |
| Badge / pill radius | 6px |
| Row step (SPEND) | 20px |
| Header height | 44px (Turing) / 26–30px (SmallTV) |
| Ring stroke | 10px (Turing) / 13–15px (SmallTV ambient) |
| Ring radius | 37px (Turing) / 50–74px (SmallTV) |
| Progress bar height | 12px |
| Divider / card border | 1px |
| Alarm frame | 6px (Turing) / 5px (SmallTV) |

## Layout карта (Turing 480×320)

```
┌───────────────────────────────────────────────┐ 44  header
│ CLAUDE USAGE      Opus 4.8      email           │
├──────────────────────────┬──────────────────────┤
│  (5H ring)  (WK ring)    │  CTX            ●     │
│   39%         9%         │  30K      / 100K      │  дясна
│   5H          WK         │  ▓▓▓░░░░░░░░░          │  колона:
│   5h33m       6d 2h      │  usage-monitoring     │  CTX
│ ┌── SPEND card ────────┐ │  Opus 4.8 · live      │  ХЕРОЙ
│ │ TODAY                │ │                       │
│ │ $33.77 ▲             │ │                       │
│ │ ───────────────────  │ │  ┌─ HEADROOM ──────┐  │
│ │ burn        $12.9/h  │ │  └─────────────────┘  │
│ │ proj    $64 · 05:14  │ │                       │
│ │ week          $81    │ │                       │
│ └──────────────────────┘ │                       │
└──────────────────────────┴──────────────────────┘
```
