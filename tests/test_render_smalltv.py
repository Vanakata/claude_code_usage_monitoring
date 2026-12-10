"""SmallTV dash (render_dashboard на 240x240): layout-и, header, PACE, hysteresis."""
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from PIL import ImageDraw

import ccusage_client as cc
import profile_client as pc
import render
import session_client as sc
import usage_client as uc

NOW = datetime.now(timezone.utc)
_REAL_DRAW = ImageDraw.Draw


def _usage(p5, pwk, rem5=timedelta(hours=2), remwk=timedelta(days=3), age_min=0):
    return uc.Usage(five_hour=uc.UsageWindow(p5, NOW + rem5),
                    seven_day=uc.UsageWindow(pwk, NOW + remwk),
                    generated_at=NOW - timedelta(minutes=age_min))


def _session(tok, others=0, model="claude-opus-4-8"):
    return sc.SessionCtx(tokens=tok, project_slug="D--Projects-demo-app", session_id="s1",
                         updated_at=NOW, model=model, others=others)


def _snap(models=("claude-sonnet-4-6",)):
    block = cc.ActiveBlock(cost_usd=1.0, total_tokens=1, elapsed_pct=10.0, remaining_min=200,
                           projected_cost=2.0, projected_tokens=2,
                           burn_cost_per_hour=1.0, models=list(models))
    return cc.Snapshot(True, block, cc.DailySnapshot(1.0, 1, 2.0, 2), NOW)


class _Rec:
    """ImageDraw, който рисува истински и пази всеки text() — (текст, цвят)."""

    def __init__(self, img, mode=None, log=None):
        self._d = _REAL_DRAW(img, mode)
        self._log = log

    def text(self, xy, text, *args, **kwargs):
        if self._log is not None:
            self._log.append((text, kwargs.get("fill")))
        return self._d.text(xy, text, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._d, name)


def _texts(usage, snap=None, session=None, mode=None, profile=None, theme="dark"):
    log = []
    with mock.patch.dict(os.environ, {"CLAUDE_USAGE_THEME": theme}), \
            mock.patch.object(ImageDraw, "Draw", lambda img, m=None: _Rec(img, m, log)):
        img = render.render_dashboard(usage, snap, 240, 240, profile=profile,
                                      session=session, mode=mode)
    return img, log


class SmallLayoutTest(unittest.TestCase):
    def test_every_mode_and_theme_renders_240(self):
        for theme in ("dark", "light"):
            for mode in (None, "5h", "wk", "ctx"):
                for usage, session in ((_usage(50, 40), _session(120_000)), (None, None)):
                    with self.subTest(theme=theme, mode=mode, data=usage is not None):
                        img, _ = _texts(usage, _snap(), session, mode, theme=theme)
                        self.assertEqual(img.size, (240, 240))

    def test_rings_fit_the_frame_below_the_header(self):
        for mode, rings in render.SMALL_RING_GEOM.items():
            for key, (cx, cy, r, _th) in rings.items():
                with self.subTest(mode=mode, ring=key):
                    # +3: WARN/PACE чертичката стърчи навън от ръба
                    self.assertGreater(cy - r - 3, render.SMALL_HDR)
                    self.assertLessEqual(cy + r + 3, 240)
                    self.assertGreaterEqual(cx - r - 3, 0)
                    self.assertLessEqual(cx + r + 3, 240)

    def test_no_cost_on_smalltv(self):
        snap = _snap()
        snap.session_cost = cc.SessionCost(12.5, 1, frozenset())
        for mode in (None, "5h", "wk", "ctx"):
            _, log = _texts(_usage(90, 90), snap, _session(200_000), mode)
            self.assertFalse([t for t, _ in log if "$" in t], mode)


class SmallHeaderTest(unittest.TestCase):
    def test_session_label_with_other_sessions(self):
        _, log = _texts(_usage(10, 10), _snap(), _session(50_000, others=2))
        self.assertIn("demo-app +2", [t for t, _ in log])

    def test_model_falls_back_to_the_session_without_ccusage(self):
        _, log = _texts(_usage(10, 10), None, _session(50_000, model="claude-opus-4-8"))
        self.assertIn("Opus 4.8", [t for t, _ in log])

    def test_stale_usage_replaces_the_model_in_amber(self):
        _, log = _texts(_usage(10, 10, age_min=14), _snap(), _session(50_000))
        self.assertIn(("DATA 14m OLD", render.DB_AMBER), log)
        self.assertNotIn("Sonnet 4.6", [t for t, _ in log])

    def test_fresh_usage_shows_the_model(self):
        _, log = _texts(_usage(10, 10, age_min=2), _snap(), _session(50_000))
        self.assertIn("Sonnet 4.6", [t for t, _ in log])

    def test_wrong_account_replaces_the_slug(self):
        prof = pc.Profile(email="user@example.com", full_name="", org_name="")
        prof.mismatch_email = "other@example.com"
        _, log = _texts(_usage(10, 10), _snap(), _session(50_000), profile=prof)
        self.assertIn(("! user@example.com", render.L_RED), log)

    def test_alarm_header(self):
        _, log = _texts(_usage(97, 10), _snap(), _session(50_000), mode="5h")
        self.assertIn("LIMIT 5H 97%", [t for t, _ in log])
        self.assertIn("ALARM ACTIVE", [t for t, _ in log])


class SmallFocusCtxHintTest(unittest.TestCase):
    def _hint(self, tok):
        _, log = _texts(_usage(10, 10), _snap(), _session(tok), mode="ctx")
        return [t for t, _ in log]

    def test_critical_asks_for_handoff_now(self):
        self.assertIn("HANDOFF NOW", self._hint(sc.CTX_LIMIT + 1_000))

    def test_warn_suggests_handoff(self):
        self.assertIn("consider /handoff", self._hint(sc.CTX_WARN + 1_000))


class PaceTest(unittest.TestCase):
    def setUp(self):
        render._apply_theme("dark")

    def test_pace_frac_is_the_elapsed_share(self):
        win = uc.UsageWindow(30, NOW + timedelta(hours=4))  # 1h от 5h изтекли
        self.assertAlmostEqual(render._pace_frac(win, render.WIN_5H_MIN), 0.2, places=2)
        self.assertIsNone(render._pace_frac(uc.UsageWindow(30, None), render.WIN_5H_MIN))

    def test_forecast_colour_is_by_risk(self):
        def fc(pct, rem_h):
            return render._pace_forecast(uc.UsageWindow(pct, NOW + timedelta(hours=rem_h)),
                                         render.WIN_5H_MIN)
        self.assertEqual(fc(40, 2.5), ("80%", render.TEAL))       # 40% за 2.5h от 5h
        self.assertEqual(fc(46, 2.5), ("92%", render.DB_AMBER))
        self.assertEqual(fc(60, 2.5), ("100%+", render.DB_RED))
        self.assertEqual(fc(5, 4.9), ("—", render.MUTED))         # първите 8% са шум

    def test_calm_shows_the_forecast_after_the_countdown(self):
        _, log = _texts(_usage(40, 10, rem5=timedelta(hours=2, minutes=30)), _snap(),
                        _session(50_000))
        self.assertIn("80%", [t for t, _ in log])


class RingTickTest(unittest.TestCase):
    def test_out_of_range_fraction_draws_nothing(self):
        d = mock.Mock()
        for frac in (None, 0, 1, 1.2):
            render._draw_ring_tick(d, (60, 60, 30, 8), frac, (255, 255, 255))
        d.bitmap.assert_not_called()

    def test_inside_the_ring_draws(self):
        d = mock.Mock()
        render._draw_ring_tick(d, (60, 60, 30, 8), 0.4, (255, 255, 255))
        d.bitmap.assert_called_once()


class SmallTvFocusHysteresisTest(unittest.TestCase):
    """display_smalltv в dash режим държи focus mode-а между push-овете."""

    def test_focus_stays_until_exit_threshold(self):
        import display_smalltv as tv
        frames = []
        with mock.patch.object(tv, "MODE", "dash"), \
                mock.patch.object(tv, "_focus_mode", None), \
                mock.patch.object(tv, "_upload_jpeg", lambda data: None), \
                mock.patch.object(tv, "_get", lambda path: ""), \
                mock.patch.object(tv.pc, "get_profile", lambda: None), \
                mock.patch.object(tv.render_mod, "render_dashboard",
                                  side_effect=lambda *a, **k: frames.append(k["mode"])
                                  or render.Image.new("RGB", (240, 240))):
            for p5 in (88, 82, 79):  # enter 85, exit 80
                tv.render(None, _usage(p5, 10), None, None)
        self.assertEqual(frames, ["5h", "5h", None])


if __name__ == "__main__":
    unittest.main()
