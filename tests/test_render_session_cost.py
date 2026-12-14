import unittest
from datetime import datetime, timezone

import ccusage_client as cc
import render


def _snap(cost_usd, unpriced: bool = False) -> cc.Snapshot:
    daily = cc.DailySnapshot(0.0, 0, 0.0, 0)
    cost = cc.SessionCost(cost_usd, 1, frozenset({"claude-new"})) if cost_usd is not None else None
    return cc.Snapshot(False, None, daily, datetime.now(timezone.utc),
                       frozenset({"claude-new"}) if unpriced else frozenset(), cost)


class SessionCostTextTest(unittest.TestCase):
    def setUp(self):
        render._apply_theme("dark")

    def test_cents_below_ten_dollars(self):
        self.assertEqual(render._session_cost(_snap(2.684)), ("$2.68", render.TXT))

    def test_whole_dollars_from_ten(self):
        self.assertEqual(render._session_cost(_snap(14.6))[0], "$15")

    def test_unpriced_cents_are_floored(self):
        self.assertEqual(render._session_cost(_snap(2.689, unpriced=True)),
                         ("≥$2.68", render.DB_AMBER))

    def test_unpriced_exact_cents_are_not_lost_to_binary_floats(self):
        self.assertEqual(render._session_cost(_snap(0.29, unpriced=True))[0], "≥$0.29")

    def test_no_session_cost(self):
        self.assertEqual(render._session_cost(_snap(None))[0], "—")
        self.assertEqual(render._session_cost(None)[0], "—")


class _TextLog:
    def __init__(self):
        self.texts = []

    def text(self, xy, text, font=None, fill=None, anchor=None):
        self.texts.append((xy, text, fill))

    def bitmap(self, *args, **kwargs):
        pass


class MiniCtxSubTest(unittest.TestCase):
    def setUp(self):
        render._apply_theme("dark")

    def _ctx_sub(self, snap):
        log = _TextLog()
        ring = {"5h": 90.0, "wk": 40.0, "ctx": 379_000}
        render._draw_minis(log, "5h", ring, {"5h": None, "wk": None}, snap, 467_000)
        cx, cy, r, _ = render.RING_GEOM["5h"]["ctx"]
        return next((text, fill) for xy, text, fill in log.texts if xy == (cx, cy + r + 18))

    def test_ctx_mini_shows_the_session_cost(self):
        self.assertEqual(self._ctx_sub(_snap(2.68)), ("$2.68", render.MUTED))

    def test_unpriced_session_cost_is_amber(self):
        self.assertEqual(self._ctx_sub(_snap(2.68, unpriced=True)), ("≥$2.68", render.DB_AMBER))


if __name__ == "__main__":
    unittest.main()
