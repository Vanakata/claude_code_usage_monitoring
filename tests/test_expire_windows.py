"""Кешираните прозорци с минал reset се нулират (uc.expire_windows, load_cache)."""
import unittest
from datetime import datetime, timedelta, timezone

import usage_client as uc


class ExpireWindowsTest(unittest.TestCase):
    NOW = datetime(2026, 12, 14, 17, 0, tzinfo=timezone.utc)

    def _u(self, five_reset, week_reset):
        return uc.Usage(five_hour=uc.UsageWindow(96.0, five_reset),
                        seven_day=uc.UsageWindow(25.0, week_reset),
                        generated_at=self.NOW - timedelta(hours=3), account_uuid="a")

    def test_passed_reset_zeroes_only_that_window(self):
        u = self._u(self.NOW - timedelta(hours=1), self.NOW + timedelta(days=3))
        e = uc.expire_windows(u, self.NOW)
        self.assertEqual((e.five_hour.utilization, e.five_hour.resets_at), (0.0, None))
        self.assertIs(e.seven_day, u.seven_day)
        self.assertEqual((e.generated_at, e.account_uuid), (u.generated_at, "a"))

    def test_nothing_passed_is_the_same_object(self):
        u = self._u(self.NOW + timedelta(hours=1), None)
        self.assertIs(uc.expire_windows(u, self.NOW), u)

    def test_reset_without_offset_is_utc_and_comparable(self):
        w = uc._parse_window({"utilization": 96, "resets_at": "2026-12-14T16:00:00"})
        self.assertEqual(w.resets_at, datetime(2026, 12, 14, 16, 0, tzinfo=timezone.utc))
        u = uc.Usage(five_hour=w, seven_day=w, generated_at=self.NOW)
        self.assertEqual(uc.expire_windows(u, self.NOW).five_hour.utilization, 0.0)


if __name__ == "__main__":
    unittest.main()
