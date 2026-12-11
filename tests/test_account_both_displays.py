"""Редът на акаунта е един и същ на Turing (header) и на SmallTV (долу): account_line."""
import os
import unittest
from unittest import mock

from PIL import ImageDraw

import render
from tests.test_render_smalltv import _REAL_DRAW, _profile, _session, _snap, _usage

SIZES = ((480, 320), (240, 240))
MODES = (None, "5h", "wk", "ctx")


class _Boxes:
    """ImageDraw, който рисува истински и пази (текст, цвят, bbox) на всеки text()."""

    def __init__(self, img, mode, out):
        self._d = _REAL_DRAW(img, mode)
        self._out = out

    def text(self, xy, text, *args, **kwargs):
        opts = {k: v for k, v in kwargs.items() if k in ("font", "anchor")}
        self._out.append((text, kwargs.get("fill"), self._d.textbbox(xy, text, **opts)))
        return self._d.text(xy, text, *args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._d, name)


def _frame(w, h, mode=None, profile=None, account=None, models=("claude-opus-4-8",)):
    out = []
    with mock.patch.dict(os.environ, {"CLAUDE_USAGE_THEME": "dark"}), \
            mock.patch.object(ImageDraw, "Draw", lambda img, m=None: _Boxes(img, m, out)):
        render.render_dashboard(_usage(10, 10), _snap(models), w, h, profile=profile,
                                session=_session(50_000), mode=mode, account=account)
    return out


class AccountLineBothDisplaysTest(unittest.TestCase):
    CASES = (
        # (profile, account) -> (текст, цвят)
        (lambda: _profile(), "match", ("dev@example.com", "MUTED")),
        (lambda: _profile(), "mismatch", ("! dev@example.com", "DB_RED")),
        (lambda: _profile(mismatch="x@example.com"), None, ("! dev@example.com", "DB_RED")),
        (lambda: _profile(), "unknown", ("? account", "DB_AMBER")),
        (lambda: None, None, ("? account", "DB_AMBER")),
        (lambda: None, "mismatch", ("! account", "DB_RED")),
    )

    def test_same_text_and_color_on_both(self):
        for prof, account, (text, color) in self.CASES:
            for w, h in SIZES:
                for mode in MODES:
                    with self.subTest(w=w, mode=mode, account=account, text=text):
                        log = [(t, c) for t, c, _ in
                               _frame(w, h, mode, prof(), account)]
                        self.assertIn((text, getattr(render, color)), log)

    def test_unknown_hides_the_email_on_turing_too(self):
        log = [t for t, _, _ in _frame(480, 320, profile=_profile(), account="unknown")]
        self.assertNotIn("dev@example.com", log)

    def test_turing_model_stays_with_the_account(self):
        log = [t for t, _, _ in _frame(480, 320, profile=None, account="unknown")]
        self.assertIn("Opus 4.8", log)

    def test_long_email_does_not_hit_the_model_on_turing(self):
        prof = _profile(email="ivan.talmazov.very.long.local.part@example-company.com")
        out = _frame(480, 320, profile=prof, account="match")
        model = next(b for t, _, b in out if t == "Opus 4.8")
        acct = next((t, b) for t, _, b in out if t.endswith("@example-company.com"))
        self.assertIn("…", acct[0])
        self.assertGreater(acct[1][0], model[2])  # започва вдясно от модела
        self.assertLessEqual(acct[1][2], 480)


if __name__ == "__main__":
    unittest.main()
