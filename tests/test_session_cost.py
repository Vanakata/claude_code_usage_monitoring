import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import ccusage_client as cc
import session_client as sc

SID = "9a001ee7-e3b8-4679-b779-55befedc4818"
OTHER_SID = "f85614de-f335-48d9-be58-aba53f72069d"


def _session_json(cost: float, *models: str) -> dict:
    return {"sessionId": SID, "totalCost": cost, "totalTokens": 7_120_000,
            "entries": [{"model": m, "costUSD": 0.0, "inputTokens": 2, "outputTokens": 10,
                         "cacheCreationTokens": 0, "cacheReadTokens": 0} for m in models]}


class ParseSessionTest(unittest.TestCase):
    def test_total_cost_not_entry_cost(self):
        cost = cc._parse_session(_session_json(2.68, "claude-opus-5-5"))
        self.assertEqual(cost, cc.SessionCost(2.68, 7_120_000, frozenset({"claude-opus-5-5"})))

    def test_models_without_tokens_are_left_out(self):
        session_json = _session_json(1.0, "claude-opus-5-5")
        session_json["entries"].append({"model": "<synthetic>", "costUSD": 0.0, "inputTokens": 0,
                                        "outputTokens": 0})
        self.assertEqual(cc._parse_session(session_json).models, {"claude-opus-5-5"})

class FetchSessionCostTest(unittest.TestCase):
    def test_session_unknown_to_ccusage_is_an_error(self):
        with mock.patch.object(cc, "_run_ccusage", return_value=None):
            with self.assertRaisesRegex(cc.CcusageError, "не познава"):
                cc._fetch_session_cost(SID)

    def test_hex_and_dashes_that_are_not_a_uuid_are_refused(self):
        with mock.patch.object(cc, "_run_ccusage") as run:
            with self.assertRaises(cc.CcusageError):
                cc._fetch_session_cost("--")
        run.assert_not_called()

    def test_id_that_is_not_a_uuid_never_reaches_the_shell(self):
        with mock.patch.object(cc, "_run_ccusage") as run:
            with self.assertRaises(cc.CcusageError):
                cc._fetch_session_cost("x&calc")
        run.assert_not_called()

    def test_malformed_json_is_ccusage_error(self):
        with mock.patch.object(cc, "_run_ccusage", return_value={"totalCost": 1.0}):
            with self.assertRaises(cc.CcusageError):
                cc._fetch_session_cost(SID)


class SessionCostCacheTest(unittest.TestCase):
    def setUp(self):
        self.clock = 1000.0
        self.responses = []
        self.calls = []
        patches = [mock.patch.object(cc.time, "monotonic", side_effect=lambda: self.clock),
                   mock.patch.object(cc, "_run_ccusage", side_effect=self._run)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.cache = cc.SessionCostCache()

    def _run(self, *args):
        self.calls.append(args)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def test_unchanged_transcripts_do_not_call_ccusage(self):
        self.responses = [_session_json(1.0, "claude-opus-5-5")]
        self.cache.get(SID, 1.0)
        self.clock += 600
        self.assertEqual(self.cache.get(SID, 1.0).cost_usd, 1.0)
        self.assertEqual(self.calls, [("session", "--id", SID)])

    def test_active_session_refreshes_at_most_once_a_minute(self):
        self.responses = [_session_json(1.0), _session_json(2.0)]
        self.cache.get(SID, 1.0)
        self.clock += 30
        self.assertEqual(self.cache.get(SID, 2.0).cost_usd, 1.0)
        self.clock += 30
        self.assertEqual(self.cache.get(SID, 3.0).cost_usd, 2.0)
        self.assertEqual(len(self.calls), 2)

    def test_other_session_is_fetched_at_once(self):
        self.responses = [_session_json(1.0), _session_json(5.0)]
        self.cache.get(SID, 1.0)
        self.assertEqual(self.cache.get(OTHER_SID, 1.0).cost_usd, 5.0)

    def test_switching_back_keeps_the_throttle(self):
        self.responses = [_session_json(1.0), _session_json(5.0)]
        self.cache.get(SID, 1.0)
        self.cache.get(OTHER_SID, 1.0)
        self.clock += 30
        self.assertEqual(self.cache.get(SID, 2.0).cost_usd, 1.0)
        self.assertEqual(len(self.calls), 2)

    def test_oldest_session_is_forgotten_beyond_the_limit(self):
        sids = [f"{i:08x}-0000-0000-0000-000000000000" for i in range(cc.SessionCostCache.MAX_SESSIONS + 1)]
        self.responses = [_session_json(float(i)) for i in range(len(sids) + 1)]
        for sid in sids:
            self.cache.get(sid, 1.0)
        self.cache.get(sids[-1], 1.0)
        self.assertEqual(len(self.calls), len(sids))
        self.cache.get(sids[0], 1.0)
        self.assertEqual(len(self.calls), len(sids) + 1)

    def test_failure_keeps_the_last_cost_of_the_same_session_and_retries_later(self):
        self.responses = [_session_json(1.0), cc.CcusageError("timeout"), _session_json(3.0)]
        self.cache.get(SID, 1.0)
        self.clock += 60
        with self.assertRaises(cc.CcusageError):
            self.cache.get(SID, 2.0)
        self.clock += 30
        self.assertEqual(self.cache.get(SID, 2.0).cost_usd, 1.0)
        self.clock += 30
        self.assertEqual(self.cache.get(SID, 2.0).cost_usd, 3.0)

    def test_failure_on_a_new_session_does_not_show_the_old_one(self):
        self.responses = [_session_json(1.0), cc.CcusageError("timeout")]
        self.cache.get(SID, 1.0)
        with self.assertRaises(cc.CcusageError):
            self.cache.get(OTHER_SID, 1.0)
        self.assertIsNone(self.cache.get(OTHER_SID, 1.0))


class SessionUnpricedTest(unittest.TestCase):
    def _snap(self, unpriced_models, cost):
        daily = cc.DailySnapshot(0.0, 0, 0.0, 0)
        return cc.Snapshot(False, None, daily, datetime.now(timezone.utc),
                           frozenset(unpriced_models), cost)

    def test_session_with_an_unpriced_model(self):
        cost = cc.SessionCost(2.0, 10, frozenset({"claude-new", "claude-opus-5-5"}))
        self.assertTrue(self._snap({"claude-new"}, cost).session_unpriced)

    def test_session_without_one(self):
        cost = cc.SessionCost(2.0, 10, frozenset({"claude-opus-5-5"}))
        self.assertFalse(self._snap({"claude-new"}, cost).session_unpriced)

    def test_no_session_cost(self):
        self.assertFalse(self._snap({"claude-new"}, None).session_unpriced)


class TranscriptsMtimeTest(unittest.TestCase):
    def test_newest_of_session_and_its_subagents(self):
        with tempfile.TemporaryDirectory() as root:
            slug = Path(root, "D--Projects-x")
            agents = slug / SID / "subagents" / "workflows" / "wf_1"
            agents.mkdir(parents=True)
            files = {slug / f"{SID}.jsonl": 100, agents / "agent-a1.jsonl": 300,
                     slug / SID / "subagents" / "agent-a1.meta.json": 900,
                     slug / f"{OTHER_SID}.jsonl": 800}
            for path, mtime in files.items():
                path.write_text("{}")
                os.utime(path, (mtime, mtime))
            ctx = sc.SessionCtx(1, "D--Projects-x", SID, datetime.now(timezone.utc), None)
            with mock.patch.object(sc, "PROJECTS_DIR", Path(root)):
                self.assertEqual(sc.transcripts_mtime(ctx), 300)

    def test_plain_subagent_directly_under_subagents(self):
        with tempfile.TemporaryDirectory() as root:
            slug = Path(root, "D--Projects-x")
            (slug / SID / "subagents").mkdir(parents=True)
            for path, mtime in ((slug / f"{SID}.jsonl", 100),
                                (slug / SID / "subagents" / "agent-a2.jsonl", 500)):
                path.write_text("{}")
                os.utime(path, (mtime, mtime))
            ctx = sc.SessionCtx(1, "D--Projects-x", SID, datetime.now(timezone.utc), None)
            with mock.patch.object(sc, "PROJECTS_DIR", Path(root)):
                self.assertEqual(sc.transcripts_mtime(ctx), 500)

    def test_no_files(self):
        with tempfile.TemporaryDirectory() as root:
            ctx = sc.SessionCtx(1, "D--Projects-x", SID, datetime.now(timezone.utc), None)
            with mock.patch.object(sc, "PROJECTS_DIR", Path(root)):
                self.assertEqual(sc.transcripts_mtime(ctx), 0.0)


if __name__ == "__main__":
    unittest.main()
