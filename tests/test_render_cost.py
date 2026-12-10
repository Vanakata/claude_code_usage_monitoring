import unittest
from datetime import datetime, timezone

import ccusage_client as cc
import render


class CostTextTest(unittest.TestCase):
    def setUp(self):
        render._apply_theme("dark")

    def test_priced(self):
        self.assertEqual(render._cost(47.4, False), ("$47", render.TXT))

    def test_unpriced_is_lower_bound_in_amber(self):
        self.assertEqual(render._cost(47.4, True, "/h"), ("≥$47/h", render.DB_AMBER))

    def test_unpriced_lower_bound_is_not_rounded_up(self):
        self.assertEqual(render._cost(47.6, True)[0], "≥$47")

    def test_missing_value(self):
        self.assertEqual(render._cost(None, True), ("—", render.TXT))


class _TextLog:
    def __init__(self):
        self.texts = []

    def text(self, xy, text, font=None, fill=None, anchor=None):
        self.texts.append((text, fill))

    def rounded_rectangle(self, *args, **kwargs):
        pass

    def line(self, *args, **kwargs):
        pass


def _snap(block_unpriced: bool, today_unpriced: bool, week_unpriced: bool,
          projected: float = 115.9) -> cc.Snapshot:
    block = cc.ActiveBlock(cost_usd=60.4, total_tokens=1, elapsed_pct=50.0, remaining_min=120,
                           projected_cost=projected, projected_tokens=2,
                           burn_cost_per_hour=23.3, unpriced=block_unpriced)
    daily = cc.DailySnapshot(79.1, 1, 412.6, 1, today_unpriced=today_unpriced,
                             week_unpriced=week_unpriced)
    return cc.Snapshot(True, block, daily, datetime.now(timezone.utc))


class CostPanelTest(unittest.TestCase):
    def setUp(self):
        render._apply_theme("dark")

    def _values(self, snap):
        log = _TextLog()
        render._draw_cost_panel(log, 300, 54, 470, 206, snap)
        labels = ("BURN", "BLOCK", "› proj", "today", "week")
        return [entry for entry in log.texts if entry[0] not in labels]

    def test_each_row_follows_its_own_flag(self):
        amber, txt = render.DB_AMBER, render.TXT
        self.assertEqual(self._values(_snap(True, False, True)), [
            ("≥$23/h", amber), ("≥$60", amber), ("≥$115", amber), ("$79", txt), ("≥$412", amber)])
        self.assertEqual(self._values(_snap(False, True, True)), [
            ("$23/h", txt), ("$60", txt), ("$116", txt), ("≥$79", amber), ("≥$412", amber)])

    def test_projection_over_cap_stays_red(self):
        values = self._values(_snap(True, False, False, projected=250.0))
        self.assertEqual(values[2], ("≥$250", render.DB_RED))


if __name__ == "__main__":
    unittest.main()
