import io
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import ccusage_client as cc

NOW = datetime(2026, 12, 10, 14, 0, tzinfo=timezone.utc)


def _period(days_ago: int) -> str:
    return (NOW.astimezone().date() - timedelta(days=days_ago)).strftime("%Y-%m-%d")


def _breakdown(model: str, cost, tokens: int = 1000) -> dict:
    return {"modelName": model, "cost": cost, "inputTokens": tokens, "outputTokens": 0,
            "cacheCreationTokens": 0, "cacheReadTokens": 0}


def _day(days_ago: int, *breakdowns: dict) -> dict:
    return {"period": _period(days_ago),
            "totalCost": sum(b["cost"] or 0 for b in breakdowns),
            "totalTokens": sum(b["inputTokens"] for b in breakdowns),
            "modelBreakdowns": list(breakdowns)}


def _blocks(*models: str) -> dict:
    return {"blocks": [{
        "isActive": True, "isGap": False,
        "startTime": "2026-12-10T12:00:00.000Z", "endTime": "2026-12-10T17:00:00.000Z",
        "costUSD": 60.0, "totalTokens": 1000, "models": list(models),
        "projection": {"totalCost": 115.0, "totalTokens": 2000},
        "burnRate": {"costPerHour": 23.0},
    }]}


class UnpricedInTest(unittest.TestCase):
    def test_tokens_without_cost_is_unpriced(self):
        days = [_day(0, _breakdown("claude-opus-6", 0.0), _breakdown("claude-opus-5-5", 4.2))]
        self.assertEqual(cc._unpriced_in(days), {"claude-opus-6"})

    def test_null_cost_is_unpriced(self):
        self.assertEqual(cc._unpriced_in([_day(0, _breakdown("claude-x", None))]), {"claude-x"})

    def test_zero_tokens_zero_cost_is_not_unpriced(self):
        self.assertEqual(cc._unpriced_in([_day(0, _breakdown("<synthetic>", 0.0, tokens=0))]),
                         frozenset())

    def test_cache_read_only_counts_as_tokens(self):
        b = _breakdown("claude-x", 0.0, tokens=0)
        b["cacheReadTokens"] = 500
        self.assertEqual(cc._unpriced_in([_day(0, b)]), {"claude-x"})

    def test_day_without_breakdowns(self):
        self.assertEqual(cc._unpriced_in([{"period": _period(0), "totalCost": 1.0}]), frozenset())


class ParseActiveBlockTest(unittest.TestCase):
    def test_block_with_unpriced_model(self):
        b = cc._parse_active_block(_blocks("claude-opus-5-5", "claude-new"), NOW,
                                   frozenset({"claude-new"}))
        self.assertTrue(b.unpriced)

    def test_unpriced_model_not_in_block(self):
        b = cc._parse_active_block(_blocks("claude-opus-5-5"), NOW, frozenset({"claude-new"}))
        self.assertFalse(b.unpriced)


class FetchSnapshotTest(unittest.TestCase):
    def _fetch(self, blocks: dict, daily: dict) -> cc.Snapshot:
        responses = {"blocks": blocks, "daily": daily}
        with mock.patch.object(cc, "_run_ccusage", side_effect=lambda cmd: responses[cmd]), \
                mock.patch.object(cc, "datetime", wraps=datetime) as dt:
            dt.now.return_value = NOW
            return cc.fetch_snapshot()

    def test_today_and_week_flags(self):
        daily = {"daily": [_day(3, _breakdown("claude-new", 0.0)),
                           _day(0, _breakdown("claude-opus-5-5", 5.0))]}
        snap = self._fetch(_blocks("claude-opus-5-5"), daily)
        self.assertFalse(snap.daily.today_unpriced)
        self.assertTrue(snap.daily.week_unpriced)
        self.assertEqual(snap.daily.today_cost, 5.0)

    def test_unpriced_day_7_days_ago_is_outside_the_week(self):
        daily = {"daily": [_day(7, _breakdown("claude-new", 0.0)),
                           _day(0, _breakdown("claude-opus-5-5", 5.0))]}
        snap = self._fetch(_blocks("claude-opus-5-5"), daily)
        self.assertFalse(snap.daily.week_unpriced)

    def test_unpriced_today(self):
        snap = self._fetch(_blocks("claude-new"), {"daily": [_day(0, _breakdown("claude-new", 0.0))]})
        self.assertTrue(snap.daily.today_unpriced)
        self.assertTrue(snap.daily.week_unpriced)

    def test_no_days(self):
        snap = self._fetch(_blocks("claude-opus-5-5"), {"daily": []})
        self.assertFalse(snap.daily.today_unpriced)
        self.assertFalse(snap.daily.week_unpriced)

    def test_null_model_name_matches_on_both_sides(self):
        b = _breakdown("x", 0.0)
        b["modelName"] = None
        snap = self._fetch(_blocks(None), {"daily": [_day(0, b)]})
        self.assertTrue(snap.block.unpriced)

    def test_unpriced_yesterday_flags_block(self):
        daily = {"daily": [_day(1, _breakdown("claude-new", 0.0)),
                           _day(0, _breakdown("claude-opus-5-5", 5.0))]}
        snap = self._fetch(_blocks("claude-new", "claude-opus-5-5"), daily)
        self.assertEqual(snap.unpriced_models, {"claude-new"})
        self.assertTrue(snap.block.unpriced)
        self.assertFalse(snap.daily.today_unpriced)

    def test_days_before_the_week_are_not_read(self):
        daily = {"daily": [_day(30, _breakdown("claude-new", 0.0)),
                           {"period": _period(8), "modelBreakdowns": ["oops"]},
                           _day(0, _breakdown("claude-opus-5-5", 5.0))]}
        snap = self._fetch(_blocks("claude-new"), daily)
        self.assertEqual(snap.unpriced_models, frozenset())
        self.assertFalse(snap.block.unpriced)

    def test_all_priced(self):
        daily = {"daily": [_day(0, _breakdown("claude-opus-5-5", 5.0))]}
        snap = self._fetch(_blocks("claude-opus-5-5"), daily)
        self.assertEqual(snap.unpriced_models, frozenset())
        self.assertFalse(snap.block.unpriced)
        self.assertFalse(snap.daily.today_unpriced)

    def test_malformed_breakdown_in_the_week_is_ccusage_error(self):
        daily = {"daily": [{"period": _period(0), "modelBreakdowns": ["oops"]}]}
        with self.assertRaises(cc.CcusageError):
            self._fetch(_blocks("claude-opus-5-5"), daily)


class PrintSnapshotTest(unittest.TestCase):
    def test_null_model_name_is_printed(self):
        daily = cc.DailySnapshot(1.0, 1, 2.0, 2, today_unpriced=True, week_unpriced=True)
        snap = cc.Snapshot(False, None, daily, NOW, frozenset({None, "claude-new"}))
        with mock.patch.object(cc, "fetch_snapshot", return_value=snap), \
                mock.patch("sys.stdout", new_callable=io.StringIO) as out:
            self.assertEqual(cc._print_snapshot(), 0)
        self.assertIn("None, claude-new", out.getvalue())
        self.assertIn("≥$2.00", out.getvalue())


if __name__ == "__main__":
    unittest.main()
