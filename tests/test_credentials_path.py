"""Избор на credentials файл, mismatch референция и хвърляне на кеша при друг акаунт.

Всичко е измислено; без мрежа (urlopen е mock-нат).
"""
import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

import profile_client as pc
import usage_client as uc


def _touch(path, body="{}"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(body)


class ResolvePathTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        env = {k: v for k, v in os.environ.items() if k != "CLAUDE_USAGE_CREDENTIALS"}
        env.update(HOME=self.home, USERPROFILE=self.home)
        p = mock.patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def test_env_wins(self):
        _touch(os.path.join(self.home, ".claude-personal", ".credentials.json"))
        custom = os.path.join(self.home, "x", "c.json")
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_CREDENTIALS": custom}):
            self.assertEqual(uc.resolve_credentials_path(), custom)

    def test_personal_when_exists(self):
        personal = os.path.join(self.home, ".claude-personal", ".credentials.json")
        _touch(personal)
        self.assertEqual(uc.resolve_credentials_path(), personal)

    def test_fallback_default(self):
        self.assertEqual(uc.resolve_credentials_path(),
                         os.path.join(self.home, ".claude", ".credentials.json"))

    def test_refresh_writes_back_to_selected_file(self):
        creds = os.path.join(self.home, ".claude-personal", ".credentials.json")
        _touch(creds, json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}}))
        resp = mock.MagicMock()
        resp.__enter__.return_value.read.return_value = json.dumps(
            {"access_token": "new", "refresh_token": "r2", "expires_in": 3600}).encode()
        with mock.patch.object(uc, "CREDENTIALS_PATH", creds), \
                mock.patch("urllib.request.urlopen", return_value=resp):
            uc.refresh_token()
        with open(creds, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["claudeAiOauth"]["accessToken"], "new")
        self.assertFalse(os.path.exists(os.path.join(self.home, ".claude", ".credentials.json")))


class ClaudeJsonRefTest(unittest.TestCase):
    def test_local_claude_json_with_oauth_account(self):
        with tempfile.TemporaryDirectory() as d:
            creds = os.path.join(d, ".credentials.json")
            local = os.path.join(d, ".claude.json")
            _touch(local, json.dumps({"oauthAccount": {"accountUuid": "u1"}}))
            self.assertEqual(pc.resolve_claude_json_path(creds), local)

    def test_falls_back_to_global(self):
        with tempfile.TemporaryDirectory() as d:
            creds = os.path.join(d, ".credentials.json")
            glob = os.path.expanduser("~/.claude.json")
            _touch(os.path.join(d, ".claude.json"), "{}")  # без oauthAccount
            self.assertEqual(pc.resolve_claude_json_path(creds), glob)
            os.remove(os.path.join(d, ".claude.json"))  # липсва
            self.assertEqual(pc.resolve_claude_json_path(creds), glob)


class CacheAccountTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = os.path.join(self.tmp.name, "usage_cache.json")
        p = mock.patch.object(uc, "CACHE_PATH", self.cache)
        p.start()
        self.addCleanup(p.stop)

    def _write(self, uuid):
        now = datetime.now(timezone.utc).isoformat()
        acc = {"uuid": uuid, "checked_at": now} if uuid else {}
        with open(self.cache, "w", encoding="utf-8") as f:
            json.dump({"generated_at": now, "account": acc,
                       "five_hour": {"utilization": 40.0, "resets_at": "2099-01-01T00:00:00Z"},
                       "seven_day": {"utilization": 10.0, "resets_at": "2099-01-05T00:00:00Z"}}, f)

    def test_same_account_kept(self):
        self._write("aaa")
        self.assertIsNotNone(uc.load_cache("aaa"))

    def test_other_account_dropped(self):
        self._write("aaa")
        self.assertIsNone(uc.load_cache("bbb"))

    def test_unknown_active_keeps_cache(self):
        self._write("aaa")
        self.assertIsNotNone(uc.load_cache(""))
        self.assertIsNotNone(uc.load_cache())

    def test_cache_without_uuid_kept(self):
        self._write(None)
        self.assertIsNotNone(uc.load_cache("bbb"))


class CacheCredentialsSourceTest(unittest.TestCase):
    """Кешът от ДРУГ credentials файл не се показва след смяна на пътя.

    Референцията (.claude.json) пада на глобалния ~/.claude.json, когато config
    dir-ът на личния акаунт няма свой oauthAccount — тогава active_uuid е на
    служебния и uuid проверката пуска кеша със служебните проценти под името на
    личния профил.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.work = os.path.join(self.tmp.name, "w", ".credentials.json")
        self.personal = os.path.join(self.tmp.name, "p", ".credentials.json")
        p = mock.patch.object(uc, "CACHE_PATH", os.path.join(self.tmp.name, "usage_cache.json"))
        p.start()
        self.addCleanup(p.stop)

    def _save(self, uuid):
        now = datetime.now(timezone.utc)
        uc.save_cache(uc.Usage(uc.UsageWindow(40.0, None), uc.UsageWindow(10.0, None),
                               generated_at=now, account_uuid=uuid, account_checked_at=now),
                      status="match")

    def test_cache_from_other_credentials_dropped(self):
        with mock.patch.object(uc, "CREDENTIALS_PATH", self.work):
            self._save("work-uuid")
        # референцията е паднала на глобалния -> активният изглежда като служебния
        with mock.patch.object(uc, "CREDENTIALS_PATH", self.personal):
            self.assertIsNone(uc.load_cache("work-uuid"))

    def test_cache_from_same_credentials_kept(self):
        with mock.patch.object(uc, "CREDENTIALS_PATH", self.personal):
            self._save("p-uuid")
            self.assertIsNotNone(uc.load_cache("p-uuid"))

    def test_no_local_path_in_cache(self):
        with mock.patch.object(uc, "CREDENTIALS_PATH", self.personal):
            self._save("p-uuid")
        with open(uc.CACHE_PATH, encoding="utf-8") as f:
            self.assertNotIn(self.tmp.name.replace("\\", "\\\\"), f.read())


if __name__ == "__main__":
    unittest.main()
