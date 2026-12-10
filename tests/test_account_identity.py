"""Идентичността на акаунта трябва да е от СЪЩИЯ token, с който са дърпани числата.

Бъгът: [profile] редът в run.log се пише само при смяна на mismatch състоянието и
profile-ът се дърпа отделно от /usage. Сменен CLI login -> свежи числа на новия
акаунт, а последният profile ред (от вчера) още казва „съвпадат“ за стария.

Всичко тук е измислено: token-и, UUID-та, имейли. Мрежата е mock-ната на ниво
urllib.request.urlopen и маршрутизира по URL + Authorization header.
"""
import io
import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

import profile_client as pc
import usage_client as uc

UUID_OLD = "00000000-0000-4000-8000-00000000000a"
UUID_NEW = "00000000-0000-4000-8000-00000000000b"
ACCOUNTS = {
    "tok-old": {"uuid": UUID_OLD, "email": "old@example.invalid"},
    "tok-new": {"uuid": UUID_NEW, "email": "new@example.invalid"},
}
USAGE_BODY = {"five_hour": {"utilization": 42.0, "resets_at": "2099-01-01T00:00:00Z"},
              "seven_day": {"utilization": 17.0, "resets_at": "2099-01-05T00:00:00Z"}}


class FakeApi:
    """Подменя urlopen: /usage и /profile отговарят според token-а в заявката."""

    def __init__(self):
        self.profile_down = False
        self.calls = []

    def __call__(self, req, timeout=None):
        token = req.get_header("Authorization").removeprefix("Bearer ")
        url = req.full_url
        self.calls.append((url.rsplit("/", 1)[-1], token))
        if url == uc.USAGE_URL:
            return io.BytesIO(json.dumps(USAGE_BODY).encode())
        if url == pc.PROFILE_URL:
            if self.profile_down:
                raise urllib.error.HTTPError(url, 503, "down", {}, None)
            acc = ACCOUNTS[token]
            return io.BytesIO(json.dumps({
                "account": {"uuid": acc["uuid"], "email": acc["email"], "full_name": "Test"},
                "organization": {"name": "Test Org"},
            }).encode())
        raise AssertionError(f"неочакван URL: {url}")

    def profile_calls(self):
        return [t for (what, t) in self.calls if what == "profile"]


class AccountIdentityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.creds = os.path.join(d, ".credentials.json")
        self.claude_json = os.path.join(d, ".claude.json")
        self.cache = os.path.join(d, "usage_cache.json")
        self.mtime = 1_700_000_000
        self.api = FakeApi()
        for p in (
            mock.patch.object(uc, "CREDENTIALS_PATH", self.creds),
            mock.patch.object(pc, "CREDENTIALS_PATH", self.creds),
            mock.patch.object(uc, "CACHE_PATH", self.cache),
            mock.patch.object(pc, "CLAUDE_JSON_PATH", self.claude_json),
            mock.patch("urllib.request.urlopen", self.api),
            # module-level кешове -> чисто състояние за всеки тест
            mock.patch.object(pc, "_cache", None),
            mock.patch.object(pc, "_cache_mtime", 0.0),
            mock.patch.object(pc, "_cj_mtime", 0.0),
            mock.patch.object(pc, "_warned", ""),
        ):
            p.start()
            self.addCleanup(p.stop)
        if hasattr(uc, "_account_memo"):
            p = mock.patch.object(uc, "_account_memo", None)
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def _login(self, token, active_uuid):
        """Симулира `claude login`: нов token в credentials + oauthAccount в ~/.claude.json."""
        self.mtime += 10  # NTFS/ext4 mtime резолюцията да не ни излъже
        with open(self.creds, "w", encoding="utf-8") as f:
            json.dump({"claudeAiOauth": {"accessToken": token}}, f)
        os.utime(self.creds, (self.mtime, self.mtime))
        with open(self.claude_json, "w", encoding="utf-8") as f:
            json.dump({"oauthAccount": {"accountUuid": active_uuid}}, f)
        os.utime(self.claude_json, (self.mtime, self.mtime))

    def _refresh_cycle(self):
        """Един fetch цикъл като в run.py: /usage + запис на кеша."""
        u = uc.fetch_usage()
        uc.save_cache(u, active_uuid=pc.active_account()[0])
        with open(self.cache, encoding="utf-8") as f:
            return json.load(f)

    def test_stale_profile_line_with_new_token_is_not_match(self):
        # вчера: token и активен акаунт са OLD -> profile проверката казва „съвпадат“
        self._login("tok-old", UUID_OLD)
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            p = pc.get_profile()
        self.assertEqual((p.account_uuid, p.mismatch_email), (UUID_OLD, ""))
        # днес: token-ът е на NEW, а активният в ~/.claude.json още е OLD.
        # Profile-ът НЕ се пре-проверява (screensaver/без дисплей -> няма render).
        self._login("tok-new", UUID_OLD)
        cache = self._refresh_cycle()
        self.assertEqual(cache["five_hour"]["utilization"], 42.0)
        acc = cache["account"]
        self.assertEqual(acc["uuid"], UUID_NEW)  # от token-а на числата, не от вчера
        self.assertIsNotNone(acc["checked_at"])
        self.assertIn(acc["status"], ("mismatch", "unknown"))
        self.assertEqual(acc["status"], "mismatch")

    def test_cache_account_matches_after_full_login_switch(self):
        self._login("tok-old", UUID_OLD)
        self.assertEqual(self._refresh_cycle()["account"]["uuid"], UUID_OLD)
        self._login("tok-new", UUID_NEW)
        acc = self._refresh_cycle()["account"]
        self.assertEqual((acc["uuid"], acc["status"]), (UUID_NEW, "match"))

    def test_lookup_failure_gives_unknown_not_previous_account(self):
        self._login("tok-old", UUID_OLD)
        self._refresh_cycle()
        self._login("tok-new", UUID_OLD)
        self.api.profile_down = True
        acc = self._refresh_cycle()["account"]
        self.assertIsNone(acc["uuid"])  # не носим стария UUID към новите числа
        self.assertIsNone(acc["checked_at"])
        self.assertEqual(acc["status"], "unknown")

    def test_lookup_once_per_token_not_every_cycle(self):
        self._login("tok-old", UUID_OLD)
        for _ in range(3):
            self._refresh_cycle()
        self.assertEqual(self.api.profile_calls(), ["tok-old"])
        self._login("tok-new", UUID_NEW)
        self._refresh_cycle()
        self.assertEqual(self.api.profile_calls(), ["tok-old", "tok-new"])

    def test_failed_lookup_is_retried_next_cycle(self):
        self._login("tok-new", UUID_NEW)
        self.api.profile_down = True
        self.assertEqual(self._refresh_cycle()["account"]["status"], "unknown")
        self.api.profile_down = False
        self.assertEqual(self._refresh_cycle()["account"]["status"], "match")

    def test_get_profile_does_not_vouch_for_old_account_when_refetch_fails(self):
        self._login("tok-old", UUID_OLD)
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            self.assertEqual(pc.get_profile().account_uuid, UUID_OLD)
        self._login("tok-new", UUID_OLD)
        self.api.profile_down = True
        p = pc.get_profile()
        # стария profile с mismatch_email="" би значело „съвпада“ за чужди числа
        self.assertTrue(p is None or p.mismatch_email)

    def test_profile_line_is_logged_when_token_account_changes(self):
        self._login("tok-old", UUID_OLD)
        with mock.patch("sys.stderr", new_callable=io.StringIO):
            pc.get_profile()
        self._login("tok-new", UUID_NEW)  # и двата пъти „съвпадат“, но акаунтът е друг
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            pc.get_profile()
        self.assertIn("[profile]", err.getvalue())
        self.assertIn("new@example.invalid", err.getvalue())

    def test_load_cache_keeps_account(self):
        self._login("tok-old", UUID_OLD)
        self._refresh_cycle()
        u = uc.load_cache()
        self.assertEqual(u.account_uuid, UUID_OLD)
        self.assertIsNotNone(u.account_checked_at)


class AccountStatusTest(unittest.TestCase):
    def test_status(self):
        self.assertEqual(uc.account_status(UUID_OLD, UUID_OLD), "match")
        self.assertEqual(uc.account_status(UUID_NEW, UUID_OLD), "mismatch")
        self.assertEqual(uc.account_status("", UUID_OLD), "unknown")
        self.assertEqual(uc.account_status(UUID_OLD, ""), "unknown")


if __name__ == "__main__":
    unittest.main()
