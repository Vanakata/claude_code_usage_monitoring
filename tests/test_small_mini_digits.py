"""SmallTV focus: числата в двата mini пръстена са вписани в кръга, не свити по ширина."""
import math
import unittest

import render


class SmallMiniDigitsTest(unittest.TestCase):
    def _inner(self):
        _, _, r, th = render._S_GEO_MINI_T
        return r - th - render._SMALL_MINI_TEXT_GAP

    def test_digits_fit_inside_the_ring(self):
        for text in ("5%", "52%", "100%", "96K", "355K", "--"):
            with self.subTest(text=text):
                s = render._circle_fit_size(text, self._inner(), 24)
                x0, y0, x1, y1 = render._font(render.FONT_BOLD, s).getbbox(text, anchor="mm")
                corner = max(math.hypot(x, y) for x in (x0, x1) for y in (y0, y1))
                self.assertLessEqual(corner, self._inner())

    def test_bigger_than_the_old_width_fit(self):
        old_fit = 2 * (26 - 8 - render._MINI_TEXT_INSET_PX)
        for text in ("52%", "100%", "96K"):
            with self.subTest(text=text):
                old = next((s for s in range(20, 9, -1)
                            if render._font(render.FONT_BOLD, s).getlength(text) <= old_fit), 9)
                self.assertGreaterEqual(render._circle_fit_size(text, self._inner(), 24), old + 3)


if __name__ == "__main__":
    unittest.main()
