"""Идентичността на акаунта трябва да е от СЪЩИЯ token, с който са дърпани числата.

Бъгът: [profile] редът в run.log се пише само при смяна на mismatch състоянието и
profile-ът се дърпа отделно от /usage. Сменен CLI login -> свежи числа на новия
акаунт, а последният profile ред (от вчера) още казва „съвпадат“ за стария.

Всичко тук е измислено: token-и, UUID-та, имейли. Мрежата е mock-ната на ниво
urllib.request.urlopen и маршрутизира по URL + Authorization header.
"""
import hashlib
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
        self.profile_body = None  # не-None -> profile връща точно това (неочаквана форма)
        self.usage_429 = False
        self.calls = []

    def __call__(self, req, timeout=None):
        token = req.get_header("Authorization").removeprefix("Bearer ")
        url = req.full_url
        self.calls.append((url.rsplit("/", 1)[-1], token))
        if url == uc.USAGE_URL:
            if self.usage_429:
                raise urllib.error.HTTPError(url, 429, "rate", {}, None)
            return io.BytesIO(json.dumps(USAGE_BODY).encode())
        if url == pc.PROFILE_URL:
            if self.profile_down:
                raise urllib.error.HTTPError(url, 503, "down", {}, None)
            if self.profile_body is not None:
                return io.BytesIO(json.dumps(self.profile_body).encode())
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
        for name in ("_account_memo", "_account_fail", "_numbers_token", "_written_status"):
            p = mock.patch.object(uc, name, None, create=True)
            p.start()
            self.addCleanup(p.stop)
        self.clock = 1000.0  # monotonic за backoff-а на profile lookup-а
        p = mock.patch.object(uc.time, "monotonic", lambda: self.clock)
        p.start()
        self.addCleanup(p.stop)
        self.last = None  # last_usage на run.py loop-а
        self.addCleanup(self.tmp.cleanup)

    def _login(self, token, active_uuid):
        """Симулира `claude login`: нов token в credentials + oauthAccount в ~/.claude.json."""
        self.mtime += 10  # NTFS/ext4 mtime резолюцията да не ни излъже
        with open(self.creds, "w", encoding="utf-8") as f:
            json.dump({"claudeAiOauth": {"accessToken": token}}, f)
        os.utime(self.creds, (self.mtime, self.mtime))
        self._set_active(active_uuid)

    def _set_active(self, active_uuid):
        """Само ~/.claude.json; None = без oauthAccount."""
        self.mtime += 10
        body = {"oauthAccount": {"accountUuid": active_uuid}} if active_uuid is not None else {}
        with open(self.claude_json, "w", encoding="utf-8") as f:
            json.dump(body, f)
        os.utime(self.claude_json, (self.mtime, self.mtime))

    def _refresh_cycle(self):
        """Един цикъл като в run._loop: fetch (грешката се глъта, кешът в паметта
        остава) + sync_cache на ВСЕКИ цикъл."""
        fresh = False
        try:
            self.last = uc.fetch_usage()
            fresh = True
        except uc.UsageError:
            pass
        if self.last is not None:
            uc.sync_cache(self.last, pc.active_account()[0], fresh)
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

    def test_failed_lookup_is_retried_after_backoff(self):
        self._login("tok-new", UUID_NEW)
        self.api.profile_down = True
        self.assertEqual(self._refresh_cycle()["account"]["status"], "unknown")
        self.api.profile_down = False
        self.clock += 601
        self.assertEqual(self._refresh_cycle()["account"]["status"], "match")

    # --- h14 №3: провален lookup не се повтаря на всеки цикъл ---
    def test_failed_lookup_backs_off_for_same_token(self):
        self._login("tok-old", UUID_OLD)
        self.api.profile_down = True
        for _ in range(3):
            self._refresh_cycle()
            self.clock += 60
        self.assertEqual(self.api.profile_calls(), ["tok-old"])
        self.clock += 600
        self._refresh_cycle()
        self.assertEqual(self.api.profile_calls(), ["tok-old", "tok-old"])

    def test_failed_lookup_backoff_does_not_block_new_token(self):
        self._login("tok-old", UUID_OLD)
        self.api.profile_down = True
        self._refresh_cycle()
        self.api.profile_down = False
        self._login("tok-new", UUID_NEW)
        self.assertEqual(self._refresh_cycle()["account"]["status"], "match")
        self.assertEqual(self.api.profile_calls(), ["tok-old", "tok-new"])

    # --- h14 №2: profile с неочаквана форма не събаря loop-а ---
    def test_malformed_profile_is_unknown_not_crash(self):
        self._login("tok-old", UUID_OLD)
        for body in ([1, 2], {"account": "низ"}, {"account": {"uuid": 7}},
                     {"account": None}, "само низ"):
            with self.subTest(body=body):
                uc._account_memo = uc._account_fail = None
                self.api.profile_body = body
                u = uc.fetch_usage()  # без AttributeError
                self.assertEqual(u.account_uuid, "")
                self.assertIsNone(u.account_checked_at)

    # --- h14 №1: status-ът се пресмята и по време на 429 backoff ---
    def test_login_switch_during_429_is_unknown_not_match(self):
        self._login("tok-old", UUID_OLD)
        self.assertEqual(self._refresh_cycle()["account"]["status"], "match")
        self.api.usage_429 = True
        self._login("tok-new", UUID_NEW)  # пълен login: и token-ът, и активният
        acc = self._refresh_cycle()["account"]
        # числата са още на OLD, а token-ът вече е друг -> не знаем
        self.assertEqual((acc["uuid"], acc["status"]), (UUID_OLD, "unknown"))
        self.api.usage_429 = False  # backoff-ът свършва -> свеж fetch с новия token
        acc = self._refresh_cycle()["account"]
        self.assertEqual((acc["uuid"], acc["status"]), (UUID_NEW, "match"))

    def test_active_switch_during_429_is_mismatch(self):
        self._login("tok-old", UUID_OLD)
        self._refresh_cycle()
        self.api.usage_429 = True
        self._set_active(UUID_NEW)  # Claude Code показва друг, token-ът е същият
        self.assertEqual(self._refresh_cycle()["account"]["status"], "mismatch")

    def test_unchanged_status_during_429_does_not_rewrite(self):
        self._login("tok-old", UUID_OLD)
        self._refresh_cycle()
        self.api.usage_429 = True
        with mock.patch.object(uc, "save_cache", wraps=uc.save_cache) as save:
            for _ in range(3):
                self._refresh_cycle()
        save.assert_not_called()

    def test_restart_then_429_is_unknown(self):
        self._login("tok-old", UUID_OLD)
        self._refresh_cycle()
        uc._numbers_token = uc._written_status = None  # нов процес
        self.last = uc.load_cache()
        self.api.usage_429 = True
        # disk кешът не доказва, че числата са от текущия token
        self.assertEqual(self._refresh_cycle()["account"]["status"], "unknown")

    def test_token_hash_not_written_to_disk(self):
        self._login("tok-old", UUID_OLD)
        self._refresh_cycle()
        self.api.usage_429 = True
        self._login("tok-new", UUID_NEW)
        self._refresh_cycle()
        with open(self.cache, encoding="utf-8") as f:
            text = f.read()
        for tok in ("tok-old", "tok-new"):
            self.assertNotIn(tok, text)
            self.assertNotIn(hashlib.sha256(tok.encode()).hexdigest(), text)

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
        self.assertIn("[profile] акаунтите пак съвпадат", err.getvalue())
        self.assertNotIn("@", err.getvalue())  # h14 №4: без имейл в „съвпадат“ реда

    # --- h14 №4: празен активен uuid е „не мога да сверя“, не „съвпадат“ ---
    def test_profile_line_without_active_account_is_not_match(self):
        self._login("tok-old", None)
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            p = pc.get_profile()
        self.assertEqual(p.mismatch_email, "")
        self.assertIn("не мога да сверя", err.getvalue())
        self.assertNotIn("съвпадат", err.getvalue())
        self.assertNotIn("@", err.getvalue())

    def test_mismatch_line_keeps_email(self):
        self._login("tok-new", UUID_OLD)
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            pc.get_profile()
        self.assertIn("ВНИМАНИЕ", err.getvalue())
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
