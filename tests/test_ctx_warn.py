import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import session_client as sc

_VARS = ("CLAUDE_USAGE_CTX_WARN", sc.HOOK_WARN_VAR)


class CtxWarnTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = Path(tmp.name) / "settings.json"
        self.calibration = Path(tmp.name) / ".context-calibration.json"
        for name, path in (("CLAUDE_SETTINGS", self.settings), ("HOOK_CACHE", self.calibration)):
            patcher = mock.patch.object(sc, name, path)
            patcher.start()
            self.addCleanup(patcher.stop)
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for var in _VARS:
            os.environ.pop(var, None)

    def _settings_env(self, **env):
        self.settings.write_text(json.dumps({"env": env}), encoding="utf-8")

    def _calibrated(self, threshold):
        self.calibration.write_text(json.dumps({"threshold": threshold}), encoding="utf-8")

    def test_own_variable_beats_the_hook(self):
        os.environ["CLAUDE_USAGE_CTX_WARN"] = "280000"
        self._settings_env(CLAUDE_HANDOFF_WARN_TOKENS="330000")
        self.assertEqual(sc._ctx_warn(), (280_000, "CLAUDE_USAGE_CTX_WARN"))

    def test_settings_env_beats_process_env_and_calibration(self):
        os.environ[sc.HOOK_WARN_VAR] = "300000"
        self._settings_env(CLAUDE_HANDOFF_WARN_TOKENS="330000")
        self._calibrated(256_245)
        self.assertEqual(sc._ctx_warn(), (330_000, sc.HOOK_WARN_VAR))

    def test_process_env_when_settings_has_no_override(self):
        os.environ[sc.HOOK_WARN_VAR] = "300000"
        self._settings_env(OTHER="1")
        self._calibrated(256_245)
        self.assertEqual(sc._ctx_warn(), (300_000, sc.HOOK_WARN_VAR))

    def test_bad_settings_value_falls_to_calibration_not_process_env(self):
        os.environ[sc.HOOK_WARN_VAR] = "300000"
        self._settings_env(CLAUDE_HANDOFF_WARN_TOKENS="330k")
        self._calibrated(256_245)
        self.assertEqual(sc._ctx_warn(), (256_245, "калибрацията на hook-а"))

    def test_calibration_without_override(self):
        self._calibrated(256_245)
        self.assertEqual(sc._ctx_warn(), (256_245, "калибрацията на hook-а"))

    def test_floor_without_override_or_calibration(self):
        self.assertEqual(sc._ctx_warn(), (sc.HOOK_FLOOR, "floor-а на hook-а"))

    def test_calibration_is_floored_but_override_is_not(self):
        self._calibrated(90_000)
        self.assertEqual(sc._ctx_warn()[0], sc.HOOK_FLOOR)
        self._settings_env(CLAUDE_HANDOFF_WARN_TOKENS="90000")
        self.assertEqual(sc._ctx_warn()[0], 90_000)

    def test_settings_with_bom(self):
        self.settings.write_text(json.dumps({"env": {sc.HOOK_WARN_VAR: "330000"}}),
                                 encoding="utf-8-sig")
        self.assertEqual(sc._hook_override(), 330_000)

    def test_broken_settings_are_no_override(self):
        for text in ("{", "[]", '{"env": []}', '{"env": null}'):
            with self.subTest(text=text):
                self.settings.write_text(text, encoding="utf-8")
                self.assertIsNone(sc._hook_override())


class HookOverrideParseTest(unittest.TestCase):
    """Каквото [int]::TryParse(...) -and > 0 приема в context-budget-watch.ps1."""

    def _override(self, raw):
        with mock.patch.object(sc, "_settings_env", return_value={sc.HOOK_WARN_VAR: raw}):
            return sc._hook_override()

    def test_accepted(self):
        for raw, want in (("330000", 330_000), (" +330000\t", 330_000), ("0330000", 330_000),
                          (str(sc._INT32_MAX), sc._INT32_MAX)):
            with self.subTest(raw=raw):
                self.assertEqual(self._override(raw), want)

    def test_refused(self):
        for raw in ("", "0", "-330000", "330_000", "330k", "330000.0", "3.3e5", "٣٣٠٠٠٠",
                    str(sc._INT32_MAX + 1), "9" * 5000, None):
            with self.subTest(raw=raw):
                self.assertIsNone(self._override(raw))


if __name__ == "__main__":
    unittest.main()
