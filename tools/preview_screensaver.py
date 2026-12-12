#!/usr/bin/env python
"""Offline preview на screensaver анимацията без дисплей -> work/saver-preview/.

  turing.gif      — цикълът на Turing (480×320, всички сцени с дишане и crossfade)
  smalltv_N.gif   — точно GIF-ът, който отива на SmallTV-то за сцена N (размерът се печата;
                    на живо там имаше ~110 KB свободен flash)

    .venv\\Scripts\\python.exe tools\\preview_screensaver.py
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import screensaver  # noqa: E402

OUT = os.path.join(ROOT, "work", "saver-preview")
TURING_FPS = 5  # колкото display.SAVER_FRAME_SEC (0.2 s)


def main() -> int:
    if not screensaver.available():
        print(f"няма сцени в {screensaver.SAVER_DIR} — виж tools/import_screensaver.py")
        return 1
    os.makedirs(OUT, exist_ok=True)
    n = round(screensaver.loop_sec() * TURING_FPS)
    frames = [screensaver.frame(k / TURING_FPS, 480, 320) for k in range(n)]
    path = os.path.join(OUT, "turing.gif")
    frames[0].save(path, save_all=True, append_images=frames[1:],
                   duration=1000 // TURING_FPS, loop=0)
    print(f"{path}  ({n} кадъра)")
    for i in range(len(screensaver.scene_paths())):
        data = screensaver.gif_bytes(i)
        path = os.path.join(OUT, f"smalltv_{i}.gif")
        with open(path, "wb") as f:
            f.write(data)
        print(f"{path}  ({len(data) // 1024} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
