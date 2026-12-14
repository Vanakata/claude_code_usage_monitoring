#!/usr/bin/env python
"""Offline preview на layout-а (без дисплей) -> work/bg-previews/layout_preview.png.

Ползва истинските display.draw_static + display.render през fake LCD, който рисува
върху PIL canvas. Само за визуална проверка.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import display as d  # noqa: E402
import render as render_mod  # noqa: E402
import usage_client as uc  # noqa: E402
import waiting_client as wc  # noqa: E402
import ccusage_client as cc  # noqa: E402
import session_client as sc  # noqa: E402


class FakeLcd:
    def __init__(self):
        self.canvas = Image.new("RGB", (480, 320), (0, 0, 0))
        self.draw = ImageDraw.Draw(self.canvas)

    def get_width(self):
        return 480

    def get_height(self):
        return 320

    def DisplayBitmap(self, path):
        self.canvas.paste(Image.open(path).convert("RGB").resize((480, 320)), (0, 0))
        self.draw = ImageDraw.Draw(self.canvas)

    def DisplayPILImage(self, img, x=0, y=0):
        self.canvas.paste(img, (x, y))

    def DisplayText(self, text, x, y, font=None, font_size=20, font_color=(255, 255, 255),
                    background_image=None, **kw):
        f = ImageFont.truetype(font, font_size)
        self.draw.text((x, y), text, font=f, fill=font_color)


now = datetime.now(timezone.utc)
usage = uc.Usage(
    five_hour=uc.UsageWindow(39.0, now + timedelta(hours=4, minutes=44)),
    seven_day=uc.UsageWindow(9.0, now + timedelta(days=6, hours=2)),
    generated_at=now,
)
block = cc.ActiveBlock(cost_usd=12.34, total_tokens=3_700_000, elapsed_pct=40.0,
                       remaining_min=284, projected_cost=64.0, projected_tokens=9_000_000,
                       burn_cost_per_hour=12.9, models=["claude-opus-4-8"])
snap = cc.Snapshot(has_active_block=True, block=block,
                   daily=cc.DailySnapshot(today_cost=33.77, today_tokens=41_000_000,
                                          week_cost=80.6, week_tokens=94_000_000),
                   generated_at=now)

session = sc.SessionCtx(
    tokens=52_500,
    project_slug="D--Projects-personal-projects-claude-code-usage-monitoring",
    session_id="preview-fake-uuid",
    updated_at=now,
    model="claude-opus-4-7",
)

fake = FakeLcd()
d.render(fake, usage, snap, session)  # render() рисува пълния dashboard кадър при първо извикване
out = os.path.join(ROOT, "work", "bg-previews", "layout_preview.png")
fake.canvas.save(out)
print("wrote", out)


# --- Екранът с чакащите сесии: 1, 3 и 6 чакащи + аларма, в двете теми ---
# Измислени проекти и заглавия (repo-то е public). Стрелката и emoji-то проверяват
# знаците, които RobotoMono няма.
def _w(project, wait, mins, title, state="waiting"):
    """Сесия във формата на devBook /api/sessions — минава през истинския parse()."""
    return {"project": project, "cwd": "C:\\src\\" + project, "sessions": [{
        "pid": 1000 + mins, "state": state, "wait": wait, "title": title, "name": None,
        "statusUpdatedAt": (now - timedelta(minutes=mins)).astimezone().isoformat(),
        "startedAt": (now - timedelta(hours=30)).astimezone().isoformat()}]}


WAITING = wc.parse({"projects": [
    _w("billing-service", "approval", 3, "Миграция на фактурите към новата схема → EF Core 10"),
    _w("web-shop", "answer", 12, "Кой от двата варианта за кешa на количката да вземем? 🛒"),
    _w("api-gateway", "approval", 41, "Rate limiting по клиент: fixed window или token bucket"),
    _w("docs-site", "action", 95, "Публикуване на release notes за 2.4"),
    _w("mobile-app-with-a-rather-long-folder-name", "answer", 7,
       "Push нотификациите не идват на Android 15 след смяната на FCM ключа и "
       "трябва да решим дали да върнем стария ключ или да преиздадем"),
    _w("infra", "answer", 1500, None),
    _w("reports", None, 2, "работи — не е в списъка", state="working"),
    _w("settings-panel", None, 30, "отворен /config — не е в списъка"),
]})
alarm_usage = uc.Usage(
    five_hour=uc.UsageWindow(97.0, now + timedelta(hours=1)),
    seven_day=uc.UsageWindow(62.0, now + timedelta(days=3)),
    generated_at=now,
)
CASES = [
    ("бюджет", None, usage),
    ("1 чакаща", WAITING[:1], usage),
    ("3 чакащи", WAITING[:3], usage),
    ("6 чакащи (+1)", WAITING, usage),
    ("3 чакащи + 5H аларма", WAITING[:3], alarm_usage),
    ("1 чакаща + аларма", WAITING[3:4], alarm_usage),
]
label_f = ImageFont.truetype(render_mod.FONT_BOLD, 14)
for theme in ("dark", "light"):
    os.environ["CLAUDE_USAGE_THEME"] = theme
    cols, pad, top = 2, 16, 24
    sheet = Image.new("RGB", (cols * (480 + pad) + pad, 3 * (320 + top + pad) + pad), (60, 60, 60))
    sd = ImageDraw.Draw(sheet)
    for i, (label, waiting, u) in enumerate(CASES):
        fake = FakeLcd()
        if waiting:
            d.render_waiting(fake, waiting, u)
        else:
            d.render(fake, u, snap, session)
        x = pad + (i % cols) * (480 + pad)
        y = pad + (i // cols) * (320 + top + pad)
        sd.text((x, y), label, font=label_f, fill=(230, 230, 230))
        sheet.paste(fake.canvas, (x, y + top))
    out = os.path.join(ROOT, "work", "bg-previews", f"waiting-{theme}.png")
    sheet.save(out)
    print("wrote", out)
