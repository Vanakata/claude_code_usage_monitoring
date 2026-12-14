"""Екранът с чакащите сесии: devBook клиентът, редът, прагът, рендерът и събуждането."""
import io
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import waiting_client as wc

# run.py обвива stdout/stderr с timestamps при import — не искаме това в изхода на тестовете
_out, _err = sys.stdout, sys.stderr
try:
    import run
finally:
    sys.stdout, sys.stderr = _out, _err

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


def _iso(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


def _item(pid, state="waiting", wait="approval", mins=1.0, **kw):
    item = {"pid": pid, "state": state, "wait": wait, "statusUpdatedAt": _iso(mins),
            "startedAt": _iso(600), "title": f"t{pid}", "name": None}
    item.update(kw)
    return item


def _payload(*projects):
    return {"projects": [{"project": name, "cwd": "C:\\src\\" + name, "sessions": list(items)}
                         for name, items in projects]}


class ParseTest(unittest.TestCase):

    def test_order_is_kind_then_oldest_and_only_waiting(self):
        got = wc.parse(_payload(
            ("a", [_item(1, wait="action", mins=50), _item(2, wait="approval", mins=2)]),
            ("b", [_item(3, wait="answer", mins=9), _item(4, wait="approval", mins=30),
                   _item(5, state="working"), _item(6, state="idle", wait=None)]),
            ("c", [_item(8, wait="answer", mins=20)]),
        ))
        self.assertEqual([s.pid for s in got], [4, 2, 8, 3, 1])
        self.assertEqual([s.kind for s in got],
                         ["approval", "approval", "answer", "answer", "action"])
        self.assertEqual(got[0].project, "b")

    def test_only_approval_answer_action_count(self):
        """Решение на Иван (14.12): `wait: null` е отворен /config или /model панел — не
        чака теб; непознат вид — също не. Не влизат, не будят екрана."""
        got = wc.parse(_payload(("a", [_item(1, wait=None, mins=90),
                                       _item(2, wait="action", mins=1),
                                       _item(3, wait="future-kind", mins=50)])))
        self.assertEqual([(s.pid, s.kind) for s in got], [(2, "action")])
        only_panel = _payload(("a", [_item(1, wait=None, mins=90)]))
        with mock.patch.object(wc, "_get", return_value=only_panel):
            self.assertEqual(wc.fetch(NOW), [])

    def test_project_falls_back_to_cwd_folder(self):
        payload = {"projects": [
            {"cwd": None, "sessions": [_item(1, cwd="D:\\Projects\\web-shop\\")]},
            {"project": "", "cwd": "/home/x/api", "sessions": [_item(2, mins=2)]},
            {"sessions": [_item(3, mins=3)]},
        ]}
        self.assertEqual([s.project for s in wc.parse(payload)], ["?", "api", "web-shop"])

    def test_title_falls_back_to_name_and_whitespace_collapses(self):
        got = wc.parse(_payload(("a", [_item(1, title="  две\n думи ", mins=3),
                                       _item(2, title="", name="vs-code-3f", mins=2),
                                       _item(3, title=None, name=None, mins=1)])))
        self.assertEqual([s.title for s in got], ["две думи", "vs-code-3f", None])

    def test_since_falls_back_like_devbook(self):
        item = _item(1, statusUpdatedAt=None, updatedAt=_iso(7))
        self.assertEqual(wc.parse(_payload(("a", [item])))[0].since, NOW - timedelta(minutes=7))
        item = _item(1, statusUpdatedAt="не е дата", startedAt=_iso(70))
        self.assertEqual(wc.parse(_payload(("a", [item])))[0].since, NOW - timedelta(minutes=70))

    def test_naive_time_is_local_not_utc(self):
        local = (NOW - timedelta(minutes=5)).astimezone().replace(tzinfo=None).isoformat()
        got = wc.parse(_payload(("a", [_item(1, statusUpdatedAt=local)])))
        self.assertEqual(got[0].since, NOW - timedelta(minutes=5))

    def test_net_seven_digit_fraction_and_offset(self):
        got = wc.parse(_payload(("a", [_item(1, statusUpdatedAt="2026-12-14T13:55:00.1234567+02:00")])))
        self.assertEqual(got[0].since.replace(microsecond=0), datetime(2026, 12, 14, 11, 55,
                                                                       tzinfo=timezone.utc))

    def test_unknown_shape_is_devbook_error(self):
        for bad in ({}, {"projects": None}, {"projects": [{"sessions": [{"pid": 1}]}]}, [], "x"):
            with self.subTest(bad=bad), self.assertRaises(wc.DevBookError):
                wc.parse(bad)


class DueTest(unittest.TestCase):

    def _s(self, since):
        return wc.WaitingSession("p", "approval", since, None, 1)

    def test_enter_threshold(self):
        with mock.patch.object(wc, "ENTER_AFTER_SEC", 10):
            self.assertFalse(wc.is_due(self._s(NOW - timedelta(seconds=9)), NOW))
            self.assertTrue(wc.is_due(self._s(NOW - timedelta(seconds=10)), NOW))
            self.assertTrue(wc.is_due(self._s(None), NOW))  # без време — брои се
            self.assertFalse(wc.is_due(self._s(NOW + timedelta(seconds=30)), NOW))

    def test_action_capped_at_two_hours_others_not(self):
        """Решение на Иван (14.12): спрял и неотворен Desktop turn — най-много 2 часа."""
        def s(kind, mins):
            return wc.WaitingSession("p", kind, NOW - timedelta(minutes=mins), None, 1)
        self.assertTrue(wc.is_due(s("action", 119), NOW))
        self.assertFalse(wc.is_due(s("action", 120), NOW))
        self.assertFalse(wc.is_due(s("action", 600), NOW))
        self.assertTrue(wc.is_due(s("approval", 600), NOW))
        self.assertTrue(wc.is_due(s("answer", 600), NOW))

    def test_action_counts_from_turn_end_not_last_status_write(self):
        turn = {"verdict": "blocked", "endedAt": _iso(180), "seen": False}
        action = _item(1, wait="action", mins=30, turn=turn)
        approval = _item(2, wait="approval", mins=30, turn=turn)  # turn-ът е само за action
        got = {s.pid: s.since for s in wc.parse(_payload(("a", [action, approval])))}
        self.assertEqual(got[1], NOW - timedelta(minutes=180))
        self.assertEqual(got[2], NOW - timedelta(minutes=30))
        with mock.patch.object(wc, "_get", return_value=_payload(("a", [action, approval]))):
            self.assertEqual([s.pid for s in wc.fetch(NOW)], [2])
        no_end = _item(3, wait="action", mins=30, turn={"verdict": "blocked", "endedAt": None})
        self.assertEqual(wc.parse(_payload(("a", [no_end])))[0].since,
                         NOW - timedelta(minutes=30))

    def test_fetch_drops_quick_approvals(self):
        payload = _payload(("a", [_item(1, mins=0.05), _item(2, mins=0.5)]))
        with mock.patch.object(wc, "_get", return_value=payload), \
                mock.patch.object(wc, "ENTER_AFTER_SEC", 10):
            self.assertEqual([s.pid for s in wc.fetch(NOW)], [2])


class _Conn:
    """Fake http.client.HTTPConnection: пише какво е викано, отговаря с `reply`."""
    reply = (200, b"{}")
    fail = None  # (фаза, изключение): "connect" | "request" | "read"
    made = []

    def __init__(self, host, port, timeout):
        self.host, self.port, self.timeout = host, port, timeout
        self.sock, self.path, self.closed = None, None, False
        _Conn.made.append(self)

    def _maybe_fail(self, phase):
        if _Conn.fail and _Conn.fail[0] == phase:
            raise _Conn.fail[1]

    def connect(self):
        self._maybe_fail("connect")
        self.sock = mock.Mock()

    def request(self, method, path, headers):
        self._maybe_fail("request")
        self.method, self.path = method, path

    def getresponse(self):
        status, body = _Conn.reply
        conn = self

        class Resp:
            def read(self):
                conn._maybe_fail("read")
                return body
        resp = Resp()
        resp.status = status
        return resp

    def close(self):
        self.closed = True


class GetTest(unittest.TestCase):

    def setUp(self):
        _Conn.reply, _Conn.fail, _Conn.made = (200, b"{}"), None, []
        p = mock.patch.object(wc.http.client, "HTTPConnection", _Conn)
        p.start()
        self.addCleanup(p.stop)

    def test_ok_with_short_connect_and_longer_read_timeout(self):
        _Conn.reply = (200, json.dumps({"projects": []}).encode())
        with mock.patch.object(wc, "DEVBOOK_URL", "http://127.0.0.1:5217"):
            self.assertEqual(wc._get(), {"projects": []})
        conn = _Conn.made[0]
        self.assertEqual((conn.host, conn.port, conn.path), ("127.0.0.1", 5217, "/api/sessions"))
        self.assertEqual(conn.timeout, wc.CONNECT_SEC)
        conn.sock.settimeout.assert_called_once_with(wc.TIMEOUT_SEC)
        self.assertLess(wc.CONNECT_SEC, wc.TIMEOUT_SEC)
        self.assertTrue(conn.closed)

    def test_failures_are_devbook_error_and_close(self):
        cases = [
            ("connect", ConnectionRefusedError(10061, "refused")),
            ("connect", TimeoutError("timed out")),
            ("read", TimeoutError("timed out")),
            ("read", wc.http.client.IncompleteRead(b"{")),
            ("request", wc.http.client.RemoteDisconnected("gone")),
        ]
        for fail in cases:
            _Conn.fail, _Conn.made = fail, []
            with self.subTest(fail=fail), self.assertRaises(wc.DevBookError):
                wc._get()
            self.assertTrue(_Conn.made[0].closed)

    def test_bad_status_and_body(self):
        for reply in ((500, b"{}"), (404, b""), (200, b"<html>"), (200, b"\xff\xfe")):
            _Conn.reply = reply
            with self.subTest(reply=reply), self.assertRaises(wc.DevBookError):
                wc._get()

    def test_bad_url_is_devbook_error_before_any_connection(self):
        for url in ("127.0.0.1:5217", "devbook", "https://127.0.0.1:5217",
                    "http://127.0.0.1:99999", "http://"):
            with self.subTest(url=url), mock.patch.object(wc, "DEVBOOK_URL", url), \
                    self.assertRaises(wc.DevBookError):
                wc._get()
        self.assertEqual(_Conn.made, [])

    def test_url_path_prefix_is_kept(self):
        with mock.patch.object(wc, "DEVBOOK_URL", "http://localhost:5218/devbook"):
            wc._get()
        self.assertEqual((_Conn.made[0].port, _Conn.made[0].path), (5218, "/devbook/api/sessions"))

    def test_explicit_port_zero_is_not_80(self):
        with mock.patch.object(wc, "DEVBOOK_URL", "http://127.0.0.1:0"):
            self.assertEqual(wc._target()[1], 0)


class _NoNetSocket:
    """socket.socket без мрежа: connect не прави нищо, а да прати байт е грешка на теста."""

    def __init__(self, *a, **k):
        pass

    def settimeout(self, t):
        pass

    def setsockopt(self, *a):
        pass

    def connect(self, addr):
        pass

    def close(self):
        pass

    def sendall(self, data):
        raise AssertionError("тестът не бива да праща нищо")


class BadUrlRealStdlibTest(unittest.TestCase):
    """Лош CLAUDE_USAGE_DEVBOOK_URL през истинския http.client: само DevBookError, иначе
    run.py пише traceback в лога на всеки тик."""

    def test_only_devbook_error(self):
        urls = ["http://[::1:5217",            # urlsplit: ValueError
                "http://[notip]:5217",
                "http://dev book:5217",        # HTTPConnection(): InvalidURL
                "http://127..0.1:5217",        # getaddrinfo: idna UnicodeError
                "http://127.0.0.1:5217/дев"]   # putrequest: ASCII UnicodeEncodeError
        with mock.patch("socket.socket", _NoNetSocket):
            for url in urls:
                with self.subTest(url=url), mock.patch.object(wc, "DEVBOOK_URL", url), \
                        self.assertRaises(wc.DevBookError):
                    wc._get()


def _sessions(n):
    kinds = ["approval", "answer", "action"]
    return [wc.WaitingSession(f"proj-{i}", kinds[i % 3], NOW - timedelta(minutes=5 + i),
                              f"заглавие {i} → нещо 🛒", 100 + i) for i in range(n)]


class RenderTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        import render
        if not os.path.exists(render.FONT_BOLD):  # без clone-а на driver либ-а (setup.ps1)
            raise unittest.SkipTest("няма шрифтовете на turing-smart-screen-python")
        cls.r = render

    def test_split(self):
        self.assertEqual(self.r.wait_split(1), (1, 0))
        self.assertEqual(self.r.wait_split(5), (5, 0))
        self.assertEqual(self.r.wait_split(6), (5, 1))

    def test_age(self):
        age = self.r.wait_age
        self.assertEqual(age(None, NOW), "?")
        self.assertEqual(age(NOW - timedelta(seconds=40), NOW), "<1 мин")
        self.assertEqual(age(NOW - timedelta(minutes=7, seconds=59), NOW), "7 мин")
        self.assertEqual(age(NOW - timedelta(minutes=65), NOW), "1ч 05м")
        self.assertEqual(age(NOW - timedelta(days=2, hours=3, minutes=1), NOW), "2д 3ч")
        self.assertEqual(age(NOW + timedelta(minutes=3), NOW), "<1 мин")

    def test_missing_glyphs_are_swapped_or_dropped(self):
        self.assertEqual(self.r.renderable("Миграция → EF  🛒 ок", self.r.FONT_REG),
                         "Миграция -> EF ок")

    def test_frames_in_both_themes(self):
        for theme in ("dark", "light"):
            for n in (1, 3, 6):
                with self.subTest(theme=theme, n=n), \
                        mock.patch.dict(os.environ, {"CLAUDE_USAGE_THEME": theme}):
                    img = self.r.render_waiting(_sessions(n), 480, 320, now=NOW)
                    self.assertEqual(img.size, (480, 320))

    def test_alarm_keeps_frame_and_red_header(self):
        import usage_client as uc
        hot = uc.Usage(five_hour=uc.UsageWindow(97.0, NOW + timedelta(hours=1)),
                       seven_day=uc.UsageWindow(10.0, NOW + timedelta(days=2)), generated_at=NOW)
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_THEME": "dark"}):
            calm = self.r.render_waiting(_sessions(3), 480, 320, now=NOW)
            alarm = self.r.render_waiting(_sessions(3), 480, 320, now=NOW, usage=hot)
            red = self.r.DB_RED
        self.assertEqual(alarm.getpixel((5, 200)), red)   # рамката
        self.assertEqual(alarm.getpixel((240, 4)), red)   # header-ът
        self.assertNotEqual(calm.getpixel((5, 200)), red)
        self.assertNotEqual(calm.getpixel((240, 4)), red)


class _FakeLcd:
    def __init__(self):
        self.calls = []

    def ScreenOff(self):
        self.calls.append("ScreenOff")

    def ScreenOn(self):
        self.calls.append("ScreenOn")


class _FakeBackend:
    def __init__(self):
        self.calls = []

    def saver_start(self, lcd):
        lcd._saver_on = True
        self.calls.append("start")

    def saver_stop(self, lcd):
        lcd._saver_on = False
        self.calls.append("stop")

    def render(self, *_a):
        self.calls.append("render")

    def render_waiting(self, lcd, waiting, usage):
        self.calls.append(("waiting", len(waiting)))


class TuringDriverTest(unittest.TestCase):

    def _drv(self):
        drv = run.TuringDriver.__new__(run.TuringDriver)
        drv.d = _FakeBackend()
        drv.lcd = _FakeLcd()
        return drv

    def _tick(self, drv, ph, waiting=()):
        with mock.patch("sys.stdout", io.StringIO()) as out, \
                mock.patch.object(run, "_status_line", return_value="budget"), \
                mock.patch.object(run, "_screen_phase", return_value=ph) as phase:
            drv.tick(None, None, None, waiting)
        return phase, out.getvalue()

    def test_waiting_wakes_from_black(self):
        drv = self._drv()
        self._tick(drv, run.OFF)
        phase, out = self._tick(drv, run.OFF, _sessions(2))
        phase.assert_not_called()  # чакаща -> буден, без да се пита сънят
        self.assertEqual(drv.lcd.calls, ["ScreenOff", "ScreenOn"])
        self.assertEqual(drv.d.calls, [("waiting", 2)])
        self.assertIsNone(drv.lcd._wait_frame)
        self.assertIn("чакат 2 — първата proj-0 (approval)", out)

    def test_waiting_wakes_from_saver_then_sleeps_by_old_rule(self):
        drv = self._drv()
        self._tick(drv, run.SAVER)
        self._tick(drv, run.SAVER, _sessions(1))
        _, out = self._tick(drv, run.SAVER)  # няма чакаща -> пак гъбите
        self.assertEqual(drv.d.calls, ["start", "stop", ("waiting", 1), "start"])
        self.assertNotIn("чакат", out)

    def test_awake_without_waiting_is_budget(self):
        drv = self._drv()
        self._tick(drv, run.AWAKE, _sessions(3))
        _, out = self._tick(drv, run.AWAKE)
        self.assertEqual(drv.d.calls, [("waiting", 3), "render"])
        self.assertIn("budget", out)

    def test_smalltv_ignores_waiting(self):
        self.assertFalse(run.SmallTvDriver.shows_waiting)
        self.assertTrue(run.TuringDriver.shows_waiting)


class WaitingFeedTest(unittest.TestCase):

    def test_logs_only_transitions(self):
        feed = run._WaitingFeed()
        err, out = io.StringIO(), io.StringIO()
        down = mock.patch.object(run.wc, "fetch", side_effect=wc.DevBookError("refused"))
        up = mock.patch.object(run.wc, "fetch", return_value=_sessions(2))
        with mock.patch("sys.stderr", err), mock.patch("sys.stdout", out):
            with down:
                self.assertEqual(feed.read(), [])
                self.assertEqual(feed.read(), [])
            with up:
                self.assertEqual(len(feed.read()), 2)
                feed.read()
            with down:
                feed.read()
        self.assertEqual(err.getvalue().count("devBook: refused — само бюджетът"), 2)
        self.assertEqual(out.getvalue().count("devBook отговаря"), 1)

    def test_parser_bug_falls_back_to_budget(self):
        feed = run._WaitingFeed()
        with mock.patch.object(run.wc, "fetch", side_effect=OverflowError("x")), \
                mock.patch("sys.stderr", io.StringIO()) as err:
            self.assertEqual(feed.read(), [])
        self.assertIn("OverflowError", err.getvalue())


class DisplayWaitingTest(unittest.TestCase):
    """display.render_waiting: пълен кадър при влизане, после само промененото."""

    @classmethod
    def setUpClass(cls):
        try:
            import display
        except Exception as exc:  # без clone-а на driver либ-а (виж setup.ps1)
            raise unittest.SkipTest(f"display не се импортира: {exc}")
        cls.display = display

    def test_full_then_only_dirty(self):
        d = self.display

        class Lcd:
            def __init__(self):
                self.boxes = []

            def DisplayPILImage(self, img, x, y):
                self.boxes.append((x, y, x + img.width, y + img.height))

        lcd = Lcd()
        lcd._pulse_on = True
        lcd._dash_base = True
        fixed = mock.patch.object(d.render_mod, "datetime", mock.Mock(now=lambda tz=None: NOW))
        with fixed, mock.patch.dict(os.environ, {"CLAUDE_USAGE_THEME": "dark"}):
            d.render_waiting(lcd, _sessions(3), None)
            self.assertEqual(lcd.boxes, [(0, 0, 480, 320)])
            self.assertFalse(lcd._pulse_on)   # иначе CTX върхът се рисува върху списъка
            self.assertFalse(lcd._dash_base)  # връщането към бюджета е пълен кадър
            lcd.boxes.clear()
            d.render_waiting(lcd, _sessions(3), None)
            self.assertEqual(lcd.boxes, [])   # нищо не е мръднало
            d.render_waiting(lcd, _sessions(2), None)
            area = sum((x2 - x) * (y2 - y) for x, y, x2, y2 in lcd.boxes)
            self.assertGreater(area, 0)
            self.assertLess(area, 480 * 320)

    def test_budget_and_saver_invalidate_the_mirror(self):
        """Бюджетът и гъбите рисуват върху списъка -> следващото влизане е пълен кадър."""
        d = self.display

        class Lcd:
            def __init__(self):
                self.boxes = []

            def DisplayPILImage(self, img, x, y):
                self.boxes.append((x, y, x + img.width, y + img.height))

        lcd = Lcd()
        full = [(0, 0, 480, 320)]
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_THEME": "dark"}), \
                mock.patch.object(d.pc, "get_profile", lambda: None), \
                mock.patch.object(d.pc, "numbers_status", lambda usage: "unknown"):
            d.render_waiting(lcd, _sessions(3), None)
            lcd.boxes.clear()
            d.render(lcd, None, None, None)           # бюджетът се връща
            self.assertEqual(lcd.boxes, full)          # пълен кадър (_dash_base е свален)
            self.assertIsNone(lcd._wait_frame)
            lcd.boxes.clear()
            d.render_waiting(lcd, _sessions(3), None)
            self.assertEqual(lcd.boxes, full)          # пак чакащите — целият екран
            d.saver_start(lcd)
            self.assertIsNone(lcd._wait_frame)


if __name__ == "__main__":
    unittest.main()
