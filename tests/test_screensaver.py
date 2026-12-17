"""Screensaver-ът: фазите (будно -> анимация -> черно), рендерът на гъбите и драйверите."""
import io
import os
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from PIL import Image, ImageChops, ImageSequence

import screensaver as saver

# run.py обвива stdout/stderr с timestamps при import — не искаме това в изхода на тестовете
_out, _err = sys.stdout, sys.stderr
try:
    import run
finally:
    sys.stdout, sys.stderr = _out, _err

NOW = datetime(2026, 12, 11, 22, 0, tzinfo=timezone.utc)


def _idle(minutes):
    return mock.patch.object(run.sc, "last_activity", return_value=NOW - timedelta(minutes=minutes))


class _Scenes:
    """Временна SAVER_DIR с две синтетични сцени (без личните картинки)."""

    def __enter__(self):
        self.dir = tempfile.mkdtemp()
        for i, color in enumerate(((200, 180, 150), (180, 40, 40))):
            img = Image.new("RGB", saver.SCENE_SIZE, (0, 0, 0))
            img.paste(color, (260, 100, 460, 400))
            img.save(os.path.join(self.dir, f"{i:02d}_test.jpg"), quality=92)
        self.patch = mock.patch.object(saver, "SAVER_DIR", self.dir)
        self.patch.start()
        saver._bases.clear()
        return self.dir

    def __exit__(self, *exc):
        self.patch.stop()
        saver._bases.clear()
        shutil.rmtree(self.dir, ignore_errors=True)


class ScreenPhaseTest(unittest.TestCase):

    def setUp(self):
        p = mock.patch.object(run.saver, "available", return_value=True)
        p.start()
        self.addCleanup(p.stop)

    def test_awake_then_saver_then_off(self):
        with mock.patch.object(run, "IDLE_MIN", 30), mock.patch.object(run, "SAVER_MIN", 30):
            with _idle(10):
                self.assertEqual(run._screen_phase(NOW), run.AWAKE)
            with _idle(45):
                self.assertEqual(run._screen_phase(NOW), run.SAVER)
            with _idle(61):
                self.assertEqual(run._screen_phase(NOW), run.OFF)

    def test_saver_min_zero_is_old_behaviour(self):
        with mock.patch.object(run, "IDLE_MIN", 30), mock.patch.object(run, "SAVER_MIN", 0), \
                _idle(31):
            self.assertEqual(run._screen_phase(NOW), run.OFF)

    def test_no_scenes_goes_black(self):
        with mock.patch.object(run.saver, "available", return_value=False), _idle(45):
            self.assertEqual(run._screen_phase(NOW), run.OFF)

    def test_no_sessions_is_off_and_io_error_is_awake(self):
        with mock.patch.object(run.sc, "last_activity", return_value=None):
            self.assertEqual(run._screen_phase(NOW), run.OFF)
        with mock.patch.object(run.sc, "last_activity", side_effect=OSError("x")), \
                mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(run._screen_phase(NOW), run.AWAKE)


class RenderTest(unittest.TestCase):

    def test_no_scenes(self):
        with mock.patch.object(saver, "SAVER_DIR", tempfile.gettempdir() + "/няма-такава"):
            self.assertFalse(saver.available())
            self.assertIsNone(saver.frame(0, 480, 320))
            self.assertEqual(saver.gif_bytes(0), b"")

    def test_frame_sizes_and_motion(self):
        with _Scenes():
            for w, h in ((480, 320), (240, 240)):
                a = saver.frame(0.0, w, h)
                self.assertEqual(a.size, (w, h))
                self.assertNotEqual(a.tobytes(), saver.frame(1.0, w, h).tobytes())
            # crossfade: в края на сцена 0 вече се вижда червеното на сцена 1
            mid = (240, 160)
            r_start = saver.frame(0.5, 480, 320).getpixel(mid)[0]
            r_fade = saver.frame(saver.SCENE_SEC - 0.05, 480, 320).getpixel(mid)
            self.assertGreater(r_fade[0] - r_fade[1], 100)
            self.assertLess(r_start - saver.frame(0.5, 480, 320).getpixel(mid)[1], 60)

    def test_gif_loops_and_fits_flash(self):
        with _Scenes():
            data = saver.gif_bytes(1)
        self.assertTrue(data.startswith(b"GIF89a"))
        # на живо SmallTV-то имаше 114 KB свободни; истинските сцени дават ~80 KB
        self.assertLess(len(data), 100 * 1024)
        gif = Image.open(io.BytesIO(data))
        self.assertEqual(gif.size, (240, 240))
        self.assertEqual(gif.info.get("loop"), 0)
        self.assertEqual(gif.n_frames, round(saver.GIF_SEC * saver.GIF_FPS))

    def test_gif_delta_frames_decode_to_the_scene(self):
        # прозрачните (непроменени) пиксели трябва да оставят предишния кадър, не черно
        with _Scenes():
            data = saver.gif_bytes(0)
            gif = Image.open(io.BytesIO(data))
            for k, fr in enumerate(ImageSequence.Iterator(gif)):
                ref = saver.scene_frame(0, k * saver.GIF_SEC / gif.n_frames, 240, 240,
                                        period=saver.GIF_SEC, breathe=False)
                diff = ImageChops.difference(fr.convert("RGB"), ref).convert("L")
                self.assertEqual(sum(diff.histogram()[60:]), 0, f"кадър {k}")

    def test_gif_cycle_is_seamless(self):
        # кадърът в t=period трябва да е кадърът в t=0, иначе GIF-ът подскача на всеки цикъл
        period = saver.GIF_SEC
        with _Scenes():
            a = saver.scene_frame(0, 0.0, 240, 240, period=period, breathe=False)
            b = saver.scene_frame(0, period, 240, 240, period=period, breathe=False)
        diff = max(abs(x - y) for x, y in zip(a.tobytes(), b.tobytes()))
        self.assertLessEqual(diff, 2)

    def test_dirty_tiles(self):
        a = Image.new("RGB", (480, 320))
        self.assertEqual(saver.dirty_tiles(None, a), [(0, 0, 480, 320)])
        self.assertEqual(saver.dirty_tiles(a, a.copy()), [])
        b = a.copy()
        b.putpixel((100, 50), (255, 255, 255))
        b.putpixel((101, 50), (255, 255, 255))
        self.assertEqual(saver.dirty_tiles(a, b), [(96, 32, 128, 64)])
        c = a.copy()
        c.paste((255, 255, 255), (30, 0, 70, 10))  # две съседни плочки -> един правоъгълник
        self.assertEqual(saver.dirty_tiles(a, c), [(0, 0, 96, 32)])


class _FakeSmallTv:
    class SmallTvError(Exception):
        pass

    def __init__(self, saver_ok=True):
        self.calls = []
        self.saver_ok = saver_ok

    def connect(self):
        self.calls.append("connect")
        return "h"

    def screen_off(self, _h):
        self.calls.append("off")

    def screen_on(self, _h):
        self.calls.append("on")

    def screen_saver(self, _h, idx):
        self.calls.append(f"saver{idx}")
        return self.saver_ok

    def render(self, *_a):
        self.calls.append("render")


def _smalltv(backend):
    drv = run.SmallTvDriver.__new__(run.SmallTvDriver)
    drv.backend = backend
    drv.handle = None
    drv.push_interval = 60
    drv.last_push_at = 0.0
    drv.phase = run.AWAKE
    drv.saver_idx = 0
    return drv


class SmallTvDriverTest(unittest.TestCase):

    def _ticks(self, drv, phases):
        with mock.patch("sys.stdout", io.StringIO()), mock.patch.object(run, "_status_line"):
            for ph in phases:
                with mock.patch.object(run, "_screen_phase", return_value=ph):
                    drv.tick(None, None, None)

    def test_gif_uploaded_once_per_sleep_and_scenes_rotate(self):
        tv = _FakeSmallTv()
        drv = _smalltv(tv)
        A, S, O = run.AWAKE, run.SAVER, run.OFF
        self._ticks(drv, [A, S, S, S, O, O, A, S])
        self.assertEqual(tv.calls,
                         ["connect", "render", "saver0", "off", "on", "render", "saver1"])

    def test_failed_gif_is_not_retried_every_tick(self):
        tv = _FakeSmallTv(saver_ok=False)
        drv = _smalltv(tv)
        self._ticks(drv, [run.SAVER, run.SAVER, run.SAVER])
        self.assertEqual(tv.calls, ["connect", "saver0"])


class SmallTvScreenSaverTest(unittest.TestCase):
    """display_smalltv.screen_saver срещу фалшиво устройство (flash, който се пълни)."""

    def _run(self, free_kb, written_kb):
        import display_smalltv as tv
        log = []

        def get(path, timeout=8):
            log.append(path)
            if path == "/space.json":
                return '{"total":3121152,"free":%d}' % (free_kb * 1024)
            if path.startswith("/filelist"):
                row = ("<a href='/image//screensaver.gif'>screensaver.gif</a></td><td>%d</td>"
                       % written_kb)
                return "<table>" + (row if written_kb is not None else "") + "</table>"
            return "OK"

        with _Scenes(), mock.patch.object(tv, "_get", get), \
                mock.patch.object(tv, "_upload", lambda *a, **k: log.append("upload")), \
                mock.patch.object(tv, "screen_off", lambda h: log.append("off")), \
                mock.patch("sys.stderr", io.StringIO()):
            ok = tv.screen_saver("h", 0)
        return ok, log

    def test_ok(self):
        ok, log = self._run(free_kb=114, written_kb=80)
        self.assertTrue(ok)
        self.assertIn("upload", log)
        self.assertTrue(any(p.startswith("/set?img=") and "screensaver.gif" in p for p in log))
        self.assertNotIn("off", log)

    def test_no_space_skips_upload(self):
        ok, log = self._run(free_kb=20, written_kb=None)
        self.assertFalse(ok)
        self.assertNotIn("upload", log)
        self.assertEqual(log[-1], "off")

    def test_empty_file_after_upload_is_deleted(self):
        # точно това се случи на живо: upload-ът върна OK, файлът стана 0 KB
        ok, log = self._run(free_kb=500, written_kb=0)
        self.assertFalse(ok)
        self.assertEqual(sum(p.startswith("/delete") for p in log), 2)  # преди и след
        self.assertFalse(any(p.startswith("/set?img=") for p in log))
        self.assertEqual(log[-1], "off")


class _FakeLcd:
    def __init__(self):
        self.calls = []

    def ScreenOff(self):
        self.calls.append("ScreenOff")

    def ScreenOn(self):
        self.calls.append("ScreenOn")


class _FakeTuringBackend:
    def __init__(self):
        self.calls = []

    def saver_start(self, lcd):
        lcd._saver_on = True
        self.calls.append("start")

    def saver_stop(self, lcd):
        lcd._saver_on = False
        self.calls.append("stop")

    def saver_step(self, lcd):
        self.calls.append("step")
        return 0.2

    def animate(self, lcd):
        self.calls.append("pulse")
        return None

    def render(self, *_a):
        self.calls.append("render")


class TuringDriverTest(unittest.TestCase):

    def _drv(self):
        drv = run.TuringDriver.__new__(run.TuringDriver)
        drv.d = _FakeTuringBackend()
        drv.lcd = _FakeLcd()
        return drv

    def _tick(self, drv, ph):
        with mock.patch("sys.stdout", io.StringIO()), mock.patch.object(run, "_status_line"), \
                mock.patch.object(run, "_screen_phase", return_value=ph):
            drv.tick(None, None, None)

    def test_saver_frames_between_ticks_then_black_then_wake(self):
        drv = self._drv()
        self._tick(drv, run.SAVER)
        self.assertEqual(drv.animate(), 0.2)          # кадрите на гъбите, не pulse
        self._tick(drv, run.SAVER)                    # без повторен start
        self._tick(drv, run.OFF)
        self.assertIsNone(drv.animate())              # черно -> нищо по serial-а
        self._tick(drv, run.AWAKE)
        self.assertEqual(drv.d.calls, ["start", "step", "stop", "render"])
        self.assertEqual(drv.lcd.calls, ["ScreenOff", "ScreenOn"])

    def test_wake_straight_from_saver_redraws_dashboard(self):
        drv = self._drv()
        self._tick(drv, run.SAVER)
        self._tick(drv, run.AWAKE)
        drv.animate()
        self.assertEqual(drv.d.calls, ["start", "stop", "render", "pulse"])
        self.assertEqual(drv.lcd.calls, [])


class TuringSaverStepTest(unittest.TestCase):
    """display.saver_step праща само променените плочки (иска turing-smart-screen-python)."""

    @classmethod
    def setUpClass(cls):
        try:
            import display
        except Exception as exc:  # без clone-а на driver либ-а (виж setup.ps1)
            raise unittest.SkipTest(f"display не се импортира: {exc}")
        cls.display = display

    def test_first_frame_full_then_only_dirty(self):
        d = self.display

        class Lcd:
            def __init__(self):
                self.boxes = []

            def DisplayPILImage(self, img, x, y):
                self.boxes.append((x, y, x + img.width, y + img.height))

        lcd = Lcd()
        with _Scenes(), mock.patch.object(d.time, "monotonic") as mono:
            mono.return_value = 100.0
            d.saver_start(lcd)
            wait = d.saver_step(lcd)
            self.assertEqual(lcd.boxes, [(0, 0, 480, 320)])
            self.assertAlmostEqual(wait, d.SAVER_FRAME_SEC)
            mono.return_value = 100.05                 # още не е време
            self.assertAlmostEqual(d.saver_step(lcd), d.SAVER_FRAME_SEC - 0.05)
            self.assertEqual(len(lcd.boxes), 1)
            mono.return_value = 100.2
            lcd.boxes.clear()
            d.saver_step(lcd)
            area = sum((x2 - x) * (y2 - y) for x, y, x2, y2 in lcd.boxes)
            self.assertGreater(area, 0)
            self.assertLess(area, 480 * 320)
            d.saver_stop(lcd)
            self.assertIsNone(d.saver_step(lcd))
            self.assertFalse(lcd._dash_base)


if __name__ == "__main__":
    unittest.main()
