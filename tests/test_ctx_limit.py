import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import display
import render
import session_client as sc

OPUS = "claude-opus-5-5"
HAIKU_DATED = "claude-haiku-4-5-20251001"
_VARS = ("CLAUDE_USAGE_CTX_LIMIT", "CLAUDE_CODE_AUTO_COMPACT_WINDOW", "DISABLE_AUTO_COMPACT",
         "DISABLE_COMPACT")


class _SettingsCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = Path(tmp.name) / "settings.json"
        patcher = mock.patch.object(sc, "CLAUDE_SETTINGS", self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in _VARS:
            os.environ.pop(var, None)
        sc.ctx_limit_of.cache_clear()
        self.addCleanup(sc.ctx_limit_of.cache_clear)

    def _settings(self, **settings):
        self.settings.write_text(json.dumps(settings), encoding="utf-8")

    def _limit(self, model=OPUS):
        return sc.ctx_limit_of(model)[0]


class CtxLimitTest(_SettingsCase):
    def test_auto_on_a_native_1m_model(self):
        self.assertEqual(sc.ctx_limit_of(OPUS), (367_000, "прозорец 400K от auto − 33K"))

    def test_auto_on_a_200k_model_with_a_date_suffix(self):
        self.assertEqual(self._limit(HAIKU_DATED), 167_000)

    def test_native_1m_by_family_and_version(self):
        for model, context in (("claude-fable-5-2", 1_000_000), ("claude-sonnet-5", 1_000_000),
                               ("claude-sonnet-4-6", 200_000), ("claude-haiku-5-5", 1_000_000),
                               ("claude-opus-4-7", 1_000_000), ("claude-opus-4-6", 200_000),
                               ("claude-opus-5", 1_000_000), ("claude-mystery-1", 1_000_000),
                               (None, 1_000_000)):
            with self.subTest(model=model):
                self.assertEqual(sc._context_of(model), context)

    def test_model_setting_beats_top_level(self):
        self._settings(modelSettings={OPUS: {"autoCompactWindow": 1_000_000}},
                       autoCompactWindow=500_000)
        self.assertEqual(sc.ctx_limit_of(OPUS), (967_000, "прозорец 1000K от modelSettings − 33K"))
        self.assertEqual(self._limit("claude-opus-4-8"), 467_000)

    def test_model_setting_matches_a_date_suffixed_model(self):
        self._settings(modelSettings={"claude-haiku-4-5": {"autoCompactWindow": 150_000}})
        self.assertEqual(self._limit(HAIKU_DATED), 117_000)

    def test_model_setting_auto_beats_top_level(self):
        self._settings(modelSettings={OPUS: {"autoCompactWindow": "auto"}},
                       autoCompactWindow=500_000)
        self.assertEqual(self._limit(), 367_000)

    def test_window_is_capped_at_the_model_context(self):
        self._settings(autoCompactWindow=1_000_000)
        self.assertEqual(self._limit(HAIKU_DATED), 167_000)

    def test_invalid_settings_windows_are_ignored(self):
        for window in (50_000, "1M", True, None, [400_000]):
            with self.subTest(window=window):
                sc.ctx_limit_of.cache_clear()
                self._settings(modelSettings={OPUS: {"autoCompactWindow": window}},
                               autoCompactWindow=500_000)
                self.assertEqual(self._limit(), 467_000)

    def test_env_window_beats_settings(self):
        self._settings(modelSettings={OPUS: {"autoCompactWindow": 1_000_000}})
        for raw, limit in (("600000", 567_000), ("500k", 467_000), ("1M", 967_000),
                           ("200", 67_000), ("5M", 967_000)):
            with self.subTest(raw=raw):
                sc.ctx_limit_of.cache_clear()
                os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = raw
                self.assertEqual(self._limit(), limit)

    def test_unparseable_env_window_is_ignored(self):
        self._settings(autoCompactWindow=500_000)
        for raw in ("", "0", "abc", "1.5M", "-400000"):
            with self.subTest(raw=raw):
                sc.ctx_limit_of.cache_clear()
                os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = raw
                self.assertEqual(self._limit(), 467_000)

    def test_settings_env_beats_process_env(self):
        os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "600000"
        self._settings(env={"CLAUDE_CODE_AUTO_COMPACT_WINDOW": "1M"})
        self.assertEqual(self._limit(), 967_000)

    def test_auto_compact_off_is_the_model_context(self):
        for settings in ({"autoCompactEnabled": False}, {"env": {"DISABLE_AUTO_COMPACT": "1"}},
                         {"env": {"DISABLE_AUTO_COMPACT": " TRUE "}}):
            with self.subTest(settings=settings):
                sc.ctx_limit_of.cache_clear()
                self._settings(autoCompactWindow=500_000, **settings)
                self.assertEqual(self._limit(), 1_000_000)
                self.assertEqual(self._limit(HAIKU_DATED), 200_000)

    def test_disable_compact_turns_auto_compaction_off_too(self):
        self._settings(env={"DISABLE_COMPACT": "1"})
        self.assertEqual(self._limit(), 1_000_000)

    def test_disable_from_the_process_env(self):
        os.environ["DISABLE_AUTO_COMPACT"] = "1"
        self.assertEqual(self._limit(), 1_000_000)

    def test_absurdly_long_env_window_is_ignored_not_raised(self):
        os.environ["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "9" * 5000
        self._settings(autoCompactWindow=500_000)
        self.assertEqual(self._limit(), 467_000)

    def test_disable_with_a_false_value_keeps_compaction(self):
        self._settings(env={"DISABLE_AUTO_COMPACT": "0"})
        self.assertEqual(self._limit(), 367_000)

    def test_own_variable_beats_everything(self):
        os.environ["CLAUDE_USAGE_CTX_LIMIT"] = "500000"
        self._settings(autoCompactEnabled=False)
        self.assertEqual(sc.ctx_limit_of(OPUS), (500_000, "CLAUDE_USAGE_CTX_LIMIT"))

    def test_session_limit_follows_its_model(self):
        self._settings(modelSettings={OPUS: {"autoCompactWindow": 1_000_000}})
        session = sc.SessionCtx(400_000, "slug", "sid", None, HAIKU_DATED)
        self.assertEqual(sc.ctx_limit(session), 167_000)
        self.assertEqual(sc.ctx_limit(None), 367_000)


class CtxFocusTest(_SettingsCase):
    def setUp(self):
        super().setUp()
        for name, value in (("FOCUS_CTX_ENTER", 280_000), ("FOCUS_CTX_EXIT", 230_000)):
            patcher = mock.patch.object(render, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = mock.patch.object(sc, "CTX_WARN", 330_000)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _mode(self, tok, model, prev=None):
        return render.pick_focus_mode(None, sc.SessionCtx(tok, "slug", "sid", None, model), prev)

    def test_band_below_warn_follows_a_low_limit(self):
        self.assertIsNone(self._mode(116_000, HAIKU_DATED))
        self.assertEqual(self._mode(117_000, HAIKU_DATED), "ctx")
        self.assertEqual(self._mode(67_000, HAIKU_DATED, prev="ctx"), "ctx")
        self.assertIsNone(self._mode(66_000, HAIKU_DATED, prev="ctx"))

    def test_band_is_unchanged_when_limit_is_above_warn(self):
        self.assertIsNone(self._mode(279_000, OPUS))
        self.assertEqual(self._mode(280_000, OPUS), "ctx")
        self.assertEqual(self._mode(230_000, OPUS, prev="ctx"), "ctx")
        self.assertIsNone(self._mode(229_000, OPUS, prev="ctx"))

    def test_band_has_a_floor_on_a_tiny_window(self):
        self._settings(autoCompactWindow=100_000)
        self.assertIsNone(self._mode(49_000, OPUS))
        self.assertEqual(self._mode(50_000, OPUS), "ctx")
        self.assertEqual(self._mode(30_000, OPUS, prev="ctx"), "ctx")
        self.assertIsNone(self._mode(29_000, OPUS, prev="ctx"))

    def test_env_override_below_the_floor_is_kept(self):
        with mock.patch.object(render, "FOCUS_CTX_ENTER", 20_000), \
             mock.patch.object(render, "FOCUS_CTX_EXIT", 10_000):
            self.assertEqual(render.ctx_focus_band(None), (20_000, 10_000))

    def test_pulse_from_the_lower_of_warn_and_limit(self):
        self.assertTrue(display._pulse_wanted(165_000, "a", 170_000, "a", 167_000))
        self.assertFalse(display._pulse_wanted(310_000, "a", 320_000, "a", 367_000))
        self.assertTrue(display._pulse_wanted(330_000, "a", 335_000, "a", 367_000))


class StatusForTest(unittest.TestCase):
    def test_buckets_against_the_given_limit(self):
        warn = sc.CTX_WARN
        self.assertEqual(sc.status_for(warn - 1, warn + 100_000), "safe")
        self.assertEqual(sc.status_for(warn, warn + 100_000), "warn")
        self.assertEqual(sc.status_for(warn + 100_000, warn + 100_000), "critical")

    def test_limit_below_warn_skips_warn(self):
        self.assertEqual(sc.status_for(170_000, 167_000), "critical")


if __name__ == "__main__":
    unittest.main()
