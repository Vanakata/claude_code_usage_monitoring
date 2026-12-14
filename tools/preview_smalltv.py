#!/usr/bin/env python
"""Offline preview на SmallTV кадъра (240x240) без дисплей -> work/smalltv-preview/*.png.

Минава през истинския render_dashboard (dash режим — default-ът на display_smalltv) с
измислени данни: calm, focus 5H/WK/CTX, аларма, стари данни — в двете теми. Кадърът
минава през същия JPEG като push-а (quality от display_smalltv), за да се види и
какво прави компресията с градиента. Размерът на JPEG-а се печата.

    .venv\\Scripts\\python.exe tools\\preview_smalltv.py [lenti|rings|dash]
"""
import io
import os
import sys
from datetime import datetime, timedelta, timezone

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import ccusage_client as cc  # noqa: E402
import render as R  # noqa: E402
import session_client as sc  # noqa: E402
import usage_client as uc  # noqa: E402

VIEW = sys.argv[1] if len(sys.argv) > 1 else "dash"
OUT_DIR = os.path.join(ROOT, "work", "smalltv-preview")
JPEG_QUALITY = 90  # като display_smalltv.JPEG_QUALITY (без import: той чете env/мрежа)
NOW = datetime.now(timezone.utc)
SNAP = cc.Snapshot(
    has_active_block=True,
    block=cc.ActiveBlock(cost_usd=12.34, total_tokens=3_700_000, elapsed_pct=40.0,
                         remaining_min=284, projected_cost=64.0, projected_tokens=9_000_000,
                         burn_cost_per_hour=12.9, models=["claude-opus-4-8"]),
    daily=cc.DailySnapshot(today_cost=33.77, today_tokens=41_000_000,
                           week_cost=80.6, week_tokens=94_000_000),
    generated_at=NOW)


def usage_of(p5, pwk, h5=(2, 13), wk_days=3, age_min=0):
    return uc.Usage(five_hour=uc.UsageWindow(p5, NOW + timedelta(hours=h5[0], minutes=h5[1])),
                    seven_day=uc.UsageWindow(pwk, NOW + timedelta(days=wk_days, hours=4)),
                    generated_at=NOW - timedelta(minutes=age_min))


def session_of(tok, others=0):
    return sc.SessionCtx(tokens=int(tok),
                         project_slug="D--Projects-personal-projects-claude-code-usage-monitoring",
                         session_id="preview-a", updated_at=NOW, model="claude-opus-4-8",
                         others=others)


# име -> (usage, session); focus mode-ът се избира като в display_smalltv
SCENES = {
    "calm": (usage_of(41, 23), session_of(84_000, others=2)),
    "calm_stale": (usage_of(63, 48, age_min=14), session_of(64_000)),
    "focus_5h": (usage_of(88, 52, h5=(1, 5)), session_of(96_000, others=1)),
    "focus_wk": (usage_of(34, 87, wk_days=1), session_of(61_000)),
    "focus_ctx_warn": (usage_of(46, 30), session_of(sc.CTX_WARN + 10_000)),
    "focus_ctx_crit": (usage_of(46, 30), session_of(sc.ctx_limit_of("claude-opus-4-8")[0] + 5_000)),
    "alarm": (usage_of(97, 71, h5=(0, 38)), session_of(130_000)),
}


def frame(usage, session):
    if VIEW == "lenti":
        return R.render_smalltv_lenti(usage, SNAP, session=session)
    if VIEW == "rings":
        return R.render_smalltv(usage, SNAP)
    mode = R.pick_focus_mode(usage, session, None)
    return R.render_dashboard(usage, SNAP, 240, 240, session=session, mode=mode)


def main() -> int:
    os.makedirs(OUT_DIR, exist_ok=True)
    for theme in ("dark", "light"):
        os.environ["CLAUDE_USAGE_THEME"] = theme
        for name, (usage, session) in SCENES.items():
            buf = io.BytesIO()
            frame(usage, session).save(buf, format="JPEG", quality=JPEG_QUALITY)
            out = os.path.join(OUT_DIR, f"{VIEW}_{name}_{theme}.png")
            Image.open(io.BytesIO(buf.getvalue())).save(out)
            print(f"{out}  (jpeg {len(buf.getvalue()) // 1024} KB)")
    return 0


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass
    sys.exit(main())
