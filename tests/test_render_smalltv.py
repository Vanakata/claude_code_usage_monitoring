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

    def __init__(self, img, mode=None, log=None, boxes=None):
        self._d = _REAL_DRAW(img, mode)
        self._log = log
        self._boxes = boxes

    def text(self, xy, text, *args, **kwargs):
        if self._log is not None:
            self._log.append((text, kwargs.get("fill")))
        if self._boxes is not None:  # (текст, bbox) — за проверка на застъпване
            opts = {k: v for k, v in kwargs.items() if k in ("font", "anchor")}
            self._boxes.append((text, self._d.textbbox(xy, text, **opts)))
        return self._d.text(xy, text, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._d, name)


def _texts(usage, snap=None, session=None, mode=None, profile=None, theme="dark",
           account=None):
    log = []
    with mock.patch.dict(os.environ, {"CLAUDE_USAGE_THEME": theme}), \
            mock.patch.object(ImageDraw, "Draw", lambda img, m=None: _Rec(img, m, log)):
        img = render.render_dashboard(usage, snap, 240, 240, profile=profile,
                                      session=session, mode=mode, account=account)
    return img, log


def _profile(email="dev@example.com", mismatch=""):
    prof = pc.Profile(email=email, full_name="", org_name="", account_uuid="uuid-token")
    prof.mismatch_email = mismatch
    return prof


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

    def test_alarm_header(self):
        _, log = _texts(_usage(97, 10), _snap(), _session(50_000), mode="5h")
        self.assertIn("LIMIT 5H 97%", [t for t, _ in log])
        self.assertIn("ALARM ACTIVE", [t for t, _ in log])


class SmallAccountTest(unittest.TestCase):
    """С1: акаунтът се вижда винаги (calm и focus); разминаване не трие slug-а."""
    MODES = (None, "5h", "wk", "ctx")

    def _log(self, mode=None, **kw):
        return _texts(_usage(10, 10), _snap(), _session(50_000), mode, **kw)[1]

    def test_account_is_always_shown(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                log = self._log(mode, profile=_profile(), account="match")
                self.assertIn(("dev@example.com", render.MUTED), log)

    def test_shown_even_without_a_status_from_the_caller(self):
        self.assertIn(("dev@example.com", render.MUTED), self._log(profile=_profile()))

    def test_mismatch_is_red_with_bang_and_keeps_the_slug(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                log = self._log(mode, profile=_profile(mismatch="other@example.com"))
                self.assertIn(("! dev@example.com", render.DB_RED), log)
                self.assertIn("demo-app", [t for t, _ in log])

    def test_mismatch_status_from_the_cache_is_red_too(self):
        log = self._log(profile=_profile(), account="mismatch")
        self.assertIn(("! dev@example.com", render.DB_RED), log)

    def test_unknown_status_is_amber_question_without_the_email(self):
        # Н2: email-ът може да е на новия login, а числата — на стария
        log = self._log(profile=_profile(), account="unknown")
        self.assertIn(("? account", render.DB_AMBER), log)
        self.assertNotIn("dev@example.com", [t for t, _ in log])

    def test_mismatch_without_profile_is_red_bang_not_question(self):
        # Н1: известното разминаване не бива да става „не знам"
        for mode in self.MODES:
            with self.subTest(mode=mode):
                log = self._log(mode, profile=None, account="mismatch")
                self.assertIn(("! account", render.DB_RED), log)
                self.assertNotIn(("? account", render.DB_AMBER), log)

    def test_nothing_but_the_account_goes_below_its_top(self):
        # Н4: реалните текстове (reset/ETA/HANDOFF/sub на mini), не константите
        limit = render.SMALL_ACCOUNT_Y - 8
        for mode in self.MODES:
            with self.subTest(mode=mode):
                img_log = []
                with mock.patch.dict(os.environ, {"CLAUDE_USAGE_THEME": "dark"}), \
                        mock.patch.object(ImageDraw, "Draw",
                                          lambda im, m=None: _Rec(im, m, None, img_log)):
                    render.render_dashboard(_usage(10, 10), _snap(),
                                            240, 240, profile=_profile(),
                                            session=_session(
                                                sc.ctx_limit_of("claude-opus-4-8")[0] + 1_000),
                                            mode=mode, account="match")
                low = [(t, b) for t, b in img_log
                       if b[3] > limit and t != "dev@example.com"]
                self.assertEqual(low, [])

    def test_no_profile_says_unknown_account(self):
        for mode in self.MODES:
            with self.subTest(mode=mode):
                self.assertIn(("? account", render.DB_AMBER), self._log(mode, profile=None))

    def test_alarm_still_shows_the_account(self):
        _, log = _texts(_usage(97, 10), _snap(), _session(50_000), "5h",
                        profile=_profile(mismatch="other@example.com"))
        self.assertIn(("! dev@example.com", render.DB_RED), log)

    def test_rings_end_above_the_account_line(self):
        for mode, rings in render.SMALL_RING_GEOM.items():
            for key, (_cx, cy, r, _th) in rings.items():
                with self.subTest(mode=mode, ring=key):
                    # буквите на реда почват 8px над baseline-а
                    self.assertLess(cy + r, render.SMALL_ACCOUNT_Y - 8)


class FitEmailTest(unittest.TestCase):
    """Н1: при рязане домейнът остава, реже се local-part-ът."""

    def setUp(self):
        self.f = render._font(render.FONT_REG, 11)  # моно: 7px на знак

    def test_short_email_is_untouched(self):
        self.assertEqual(render._fit_email("a@b.bg", self.f, 200, "! "), "! a@b.bg")

    def test_long_email_keeps_the_domain(self):
        email = "firstname.lastname.long@example.bg"  # 34 знака
        out = render._fit_email(email, self.f, 20 * 7, "! ")
        self.assertTrue(out.startswith("! first"), out)
        self.assertTrue(out.endswith("…@example.bg"), out)
        self.assertLessEqual(self.f.getlength(out), 20 * 7)

    def test_domain_too_long_cuts_the_end(self):
        out = render._fit_email("x@very-long-subdomain.example.com", self.f, 10 * 7)
        self.assertTrue(out.endswith("…"), out)
        self.assertLessEqual(self.f.getlength(out), 10 * 7)

    def test_text_without_at_is_cut_at_the_end(self):
        out = render._fit_email("account-name-that-is-long", self.f, 8 * 7, "? ")
        self.assertTrue(out.startswith("? acc") and out.endswith("…"), out)


class SmallBackgroundTest(unittest.TestCase):
    """С2: small фонът е без Bayer dither (JPEG-ът го разваля), big остава с него."""

    def test_small_is_not_quantised_to_565(self):
        for theme in ("dark", "light"):
            px = render._background(theme, 240, 240).getdata(0)  # червеният канал
            self.assertTrue(any(v % 8 for v in px), theme)

    def test_big_stays_dithered_to_565(self):
        for theme in ("dark", "light"):
            img = render._background(theme, 480, 320)
            self.assertFalse(any(v % 8 for v in img.getdata(0)), theme)
            self.assertFalse(any(v % 4 for v in img.getdata(1)), theme)


class SharedLinesTest(unittest.TestCase):
    """Н2: ETA и CTX hint-ът са общи за big и small — праговете не могат да се разминат."""

    def setUp(self):
        render._apply_theme("dark")

    def _eta(self, pct, rem_h, big):
        win = uc.UsageWindow(pct, NOW + timedelta(hours=rem_h))
        return render._eta_line(win, pct, render.WIN_5H_MIN, big)

    def test_alarm_active_at_the_threshold(self):
        for big in (True, False):
            self.assertEqual(self._eta(render.ALARM_PCT, 2, big), ("ALARM ACTIVE", render.DB_RED))

    def test_same_colour_big_and_small(self):
        # 90% за 4h -> 95% след ~13 мин (червено); 60% за 1h -> ~35 мин (кехлибар);
        # 20% за 1h -> ~3h45 (muted)
        for pct, rem_h, col in ((90, 1, render.DB_RED), (60, 4, render.DB_AMBER),
                                (20, 4, render.MUTED)):
            with self.subTest(pct=pct):
                self.assertEqual(self._eta(pct, rem_h, True)[1], col)
                self.assertEqual(self._eta(pct, rem_h, False)[1], col)

    def test_only_spacing_differs(self):
        big, small = self._eta(60, 4, True)[0], self._eta(60, 4, False)[0]
        self.assertEqual(big.replace("  ", " "), small)
        self.assertEqual(render._eta_line(None, None, render.WIN_5H_MIN, True)[0], "ETA: —")
        self.assertEqual(render._eta_line(None, None, render.WIN_5H_MIN, False)[0], "ETA —")

    def test_ctx_hint(self):
        self.assertEqual(render._ctx_hint("critical"),
                         ("HANDOFF NOW", (255, 255, 255), render.DB_RED))
        self.assertEqual(render._ctx_hint("warn"), ("consider /handoff", render.DB_AMBER, None))
        self.assertIsNone(render._ctx_hint("safe"))
        self.assertIsNone(render._ctx_hint(None))


class SmallFocusCtxHintTest(unittest.TestCase):
    def _hint(self, tok):
        _, log = _texts(_usage(10, 10), _snap(), _session(tok), mode="ctx")
        return [t for t, _ in log]

    def test_critical_asks_for_handoff_now(self):
        self.assertIn("HANDOFF NOW", self._hint(sc.ctx_limit_of("claude-opus-4-8")[0] + 1_000))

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
                mock.patch.object(tv.pc, "numbers_status", lambda usage: "unknown"), \
                mock.patch.object(tv.render_mod, "render_dashboard",
                                  side_effect=lambda *a, **k: frames.append(
                                      (k["mode"], k["account"]))
                                  or render.Image.new("RGB", (240, 240))):
            for p5 in (88, 82, 79):  # enter 85, exit 80
                tv.render(None, _usage(p5, 10), None, None)
        self.assertEqual(frames, [("5h", "unknown"), ("5h", "unknown"), (None, "unknown")])


class SmallTvAccountStatusTest(unittest.TestCase):
    """display_smalltv подава на dash статуса на числата като в usage_cache.json."""

    def setUp(self):
        import display_smalltv as tv
        self.tv = tv

    def test_no_numbers_no_status(self):
        self.assertIsNone(self.tv.pc.numbers_status(None))

    def test_uses_current_status_against_the_active_account(self):
        calls = []
        with mock.patch.object(self.tv.pc, "active_account",
                               lambda: ("uuid-active", "dev@example.com")), \
                mock.patch.object(self.tv.uc, "current_status",
                                  lambda u, active: calls.append(active) or "mismatch"):
            self.assertEqual(self.tv.pc.numbers_status(_usage(10, 10)), "mismatch")
        self.assertEqual(calls, ["uuid-active"])

    def test_real_chain_new_token_is_unknown(self):
        # Н4: без mock на current_status — token ≠ _numbers_token -> unknown -> „?"
        usage = _usage(10, 10)
        usage.account_uuid = "uuid-active"
        with mock.patch.object(self.tv.pc, "active_account",
                               lambda: ("uuid-active", "dev@example.com")), \
                mock.patch.object(self.tv.uc, "_read_token", lambda: "new-token"), \
                mock.patch.object(self.tv.uc, "_numbers_token", "hash-of-old-token"):
            status = self.tv.pc.numbers_status(usage)
        self.assertEqual(status, "unknown")
        _, log = _texts(usage, _snap(), _session(50_000), profile=_profile(), account=status)
        self.assertIn(("? account", render.DB_AMBER), log)

    def test_real_chain_same_token_other_account_is_mismatch(self):
        usage = _usage(10, 10)
        usage.account_uuid = "uuid-old"
        key = self.tv.uc._token_key("tok")
        with mock.patch.object(self.tv.pc, "active_account",
                               lambda: ("uuid-active", "dev@example.com")), \
                mock.patch.object(self.tv.uc, "_read_token", lambda: "tok"), \
                mock.patch.object(self.tv.uc, "_numbers_token", key):
            self.assertEqual(self.tv.pc.numbers_status(usage), "mismatch")

    def test_error_is_unknown_not_match(self):
        def boom(*_a):
            raise OSError("нечетим файл")
        with mock.patch.object(self.tv.pc, "active_account", boom):
            self.assertEqual(self.tv.pc.numbers_status(_usage(10, 10)), "unknown")


class SmallTvDefaultModeTest(unittest.TestCase):
    """Default-ът е dash: SmallTV показва същия изглед като Turing."""

    def test_default_is_dash(self):
        import importlib

        import display_smalltv as tv
        try:
            with mock.patch.dict(os.environ):
                os.environ.pop("CLAUDE_USAGE_SMALLTV_MODE", None)
                importlib.reload(tv)
                self.assertEqual(tv.MODE, "dash")
                os.environ["CLAUDE_USAGE_SMALLTV_MODE"] = "lenti"
                importlib.reload(tv)
                self.assertEqual(tv.MODE, "lenti")
        finally:
            importlib.reload(tv)  # обратно към env-а на процеса


if __name__ == "__main__":
    unittest.main()
