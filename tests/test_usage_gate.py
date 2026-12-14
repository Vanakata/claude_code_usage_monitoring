"""/usage се дърпа само докато има дисплей и екранът е буден (run._shows_usage)."""
import io
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

# run.py обвива stdout/stderr с timestamps при import — не искаме това в изхода на тестовете
_out, _err = sys.stdout, sys.stderr
try:
    import run
finally:
    sys.stdout, sys.stderr = _out, _err

uc = run.uc


class _FakeDriver:
    shows_session_cost = False

    def __init__(self, present, shows_waiting=False):
        self.present = present
        self.shows_waiting = shows_waiting
        self.seen = []

    def tick(self, usage, snap, session, waiting=()):
        self.seen.append(usage)

    def animate(self):
        return None


def _usage():
    return SimpleNamespace(generated_at=datetime.now(timezone.utc))


def _run_loop(drivers, phases, fetch, expire=lambda u, _now: u, cache=None, waiting=None):
    """Върти _loop за len(phases) итерации; phases[i] е фазата на екрана в итерация i,
    waiting[i] — чакащите, които devBook връща в итерация i."""
    out = io.StringIO()
    stops = [None] * (len(phases) - 1) + [KeyboardInterrupt]
    feed = mock.Mock()
    feed.return_value.read.side_effect = waiting or [[]] * len(phases)
    with mock.patch.object(run.faulthandler, "dump_traceback_later"), \
            mock.patch.object(uc, "load_cache", return_value=cache), \
            mock.patch.object(uc, "fetch_usage", fetch), \
            mock.patch.object(uc, "expire_windows", side_effect=expire), \
            mock.patch.object(uc, "sync_cache"), \
            mock.patch.object(run.pc, "active_account", return_value=("uuid", "x")), \
            mock.patch.object(run, "_snapshot", return_value=None), \
            mock.patch.object(run, "_session", return_value=None), \
            mock.patch.object(run, "_WaitingFeed", feed), \
            mock.patch.object(run, "_screen_phase", side_effect=phases) as phase, \
            mock.patch.object(run, "_idle_until", side_effect=stops), \
            mock.patch("sys.stdout", out), mock.patch("sys.stderr", io.StringIO()):
        run._loop(drivers)
    return out.getvalue(), phase


class LoopGateTest(unittest.TestCase):

    def test_no_display_never_fetches(self):
        fetch = mock.Mock(return_value=_usage())
        drv = _FakeDriver(present=False)
        _, phase = _run_loop([drv], [run.AWAKE] * 3, fetch)
        fetch.assert_not_called()
        phase.assert_not_called()  # без дисплей не сканира транскриптите
        self.assertEqual(drv.seen, [None, None, None])

    def test_awake_display_fetches_before_the_first_tick(self):
        u = _usage()
        fetch = mock.Mock(return_value=u)
        drv = _FakeDriver(present=True)
        _run_loop([drv], [run.AWAKE], fetch)
        fetch.assert_called_once()
        self.assertEqual(drv.seen, [u])

    def test_one_of_two_displays_is_enough(self):
        fetch = mock.Mock(return_value=_usage())
        _run_loop([_FakeDriver(False), _FakeDriver(True)], [run.AWAKE], fetch)
        fetch.assert_called_once()

    def test_screensaver_and_black_pause_and_wake_fetches_at_once(self):
        u = _usage()
        fetch = mock.Mock(return_value=u)
        drv = _FakeDriver(present=True)
        _run_loop([drv], [run.OFF, run.SAVER, run.AWAKE], fetch)
        fetch.assert_called_once()
        self.assertEqual(drv.seen, [None, None, u])

    def test_pause_keeps_the_429_backoff(self):
        fetch = mock.Mock(side_effect=uc.UsageError("usage 429"))
        _run_loop([_FakeDriver(True)], [run.AWAKE, run.OFF, run.AWAKE], fetch)
        fetch.assert_called_once()  # будно след паузата, но backoff-ът (60s) още тече

    def test_drivers_get_the_cache_with_expired_windows_zeroed(self):
        expired = _usage()
        drv = _FakeDriver(present=False)
        _run_loop([drv], [run.AWAKE], mock.Mock(), expire=lambda _u, _now: expired,
                  cache=_usage())
        self.assertEqual(drv.seen, [expired])

    def test_logs_the_start_state_and_then_only_the_change(self):
        fetch = mock.Mock(return_value=_usage())
        out, _ = _run_loop([_FakeDriver(True)], [run.OFF, run.AWAKE, run.AWAKE, run.OFF], fetch)
        self.assertEqual(out.count("[run] usage: пауза"), 2)
        self.assertEqual(out.count("[run] usage: дърпам"), 1)
        self.assertLess(out.index("дърпам"), out.rindex("пауза"))

    def test_waiting_session_does_not_reopen_the_gate(self):
        # екранът с чакащите буди Turing-а, но одобрение без таван, оставено вечерта,
        # би дърпало цяла нощ -> алармата му е от кеша (решение на Иван, 14.12)
        u = _usage()
        fetch = mock.Mock(return_value=_usage())
        drv = _FakeDriver(present=True, shows_waiting=True)
        w = [object()]
        with mock.patch.object(run, "API_INTERVAL", 0):
            _run_loop([drv], [run.OFF] * 3, fetch, cache=u, waiting=[w, w, w])
        fetch.assert_not_called()
        self.assertEqual(drv.seen, [u, u, u])


class InitialPresenceTest(unittest.TestCase):
    """До първия tick дисплеят се брои за наличен — иначе първият fetch е след първия кадър."""

    def test_turing(self):
        with mock.patch.dict(sys.modules, {"display": SimpleNamespace()}), \
                mock.patch.object(run, "kill_turmo"):
            self.assertTrue(run.TuringDriver().present)

    def test_smalltv(self):
        self.assertTrue(run.SmallTvDriver().present)


class _Lcd(SimpleNamespace):
    def closeSerial(self):
        pass


class TuringPresentTest(unittest.TestCase):

    def setUp(self):
        self.drv = run.TuringDriver.__new__(run.TuringDriver)
        self.drv.lcd = None
        self.drv.present = True
        self.drv.d = SimpleNamespace(connect=lambda _port: _Lcd(), render=lambda *_a: None,
                                     animate=mock.Mock(side_effect=OSError("serial")))
        for p in (mock.patch.object(run, "SETTLE_SECONDS", 0),
                  mock.patch.object(run, "_ensure_free", return_value=True),
                  mock.patch.object(run, "_screen_phase", return_value=run.AWAKE),
                  mock.patch.object(run, "_status_line", return_value=""),
                  mock.patch("sys.stdout", io.StringIO()),
                  mock.patch("sys.stderr", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)

    def _tick(self, port):
        with mock.patch.object(run, "_resolve_port", return_value=port):
            self.drv.tick(None, None, None)

    def test_unplugged_is_absent_and_replug_is_present(self):
        self._tick(None)
        self.assertFalse(self.drv.present)
        self._tick("COM11")
        self.assertTrue(self.drv.present)
        self.assertIsNotNone(self.drv.lcd)

    def test_busy_port_is_absent(self):
        with mock.patch.object(run, "_ensure_free", return_value=False):
            self._tick("COM11")
        self.assertFalse(self.drv.present)

    def test_serial_drop_in_animate_is_not_absence(self):
        self._tick("COM11")
        self.assertIsNone(self.drv.animate())
        self.assertIsNone(self.drv.lcd)   # drop-нат — следващият tick го вдига
        self.assertTrue(self.drv.present)


class _Tv:
    class SmallTvError(Exception):
        pass

    def __init__(self):
        self.connect_fails = False
        self.render_fails = False

    def connect(self):
        if self.connect_fails:
            raise self.SmallTvError("timed out")
        return "h"

    def render(self, *_a):
        if self.render_fails:
            raise self.SmallTvError("push")


class SmallTvPresentTest(unittest.TestCase):

    def setUp(self):
        self.tv = _Tv()
        drv = run.SmallTvDriver.__new__(run.SmallTvDriver)
        drv.backend, drv.handle, drv.push_interval = self.tv, None, 0
        drv.last_push_at, drv.phase, drv.saver_idx, drv.present = 0.0, run.AWAKE, 0, True
        self.drv = drv
        for p in (mock.patch.object(run, "_screen_phase", return_value=run.AWAKE),
                  mock.patch.object(run, "_status_line", return_value=""),
                  mock.patch("sys.stdout", io.StringIO()),
                  mock.patch("sys.stderr", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)

    def test_unreachable_is_absent_and_reachable_again_is_present(self):
        self.tv.connect_fails = True
        self.drv.tick(None, None, None)
        self.assertFalse(self.drv.present)
        self.tv.connect_fails = False
        self.drv.tick(None, None, None)
        self.assertTrue(self.drv.present)

    def test_failed_push_is_not_absence(self):
        self.drv.tick(None, None, None)
        self.tv.render_fails = True
        self.drv.tick(None, None, None)
        self.assertIsNone(self.drv.handle)   # reconnect на следващия tick
        self.assertTrue(self.drv.present)


if __name__ == "__main__":
    unittest.main()
