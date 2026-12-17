#!/usr/bin/env python
"""Внася картинки (напр. PNG export на Canva тапет) като сцени за screensaver-а.

Всяка картинка се реже по центъра до 3:2 и се смалява до 720×480 -> assets/screensaver/
NN_<име>.jpg. От този формат screensaver.py вади и 480×320 (Turing), и 240×240
(SmallTV, центриран квадрат 480×480), затова героят трябва да е в средната
третина и на тъмен фон. Редът на сцените е по NN.

    .venv\\Scripts\\python.exe tools\\import_screensaver.py lions_mane_b.png lions_mane_a.png fly_agaric.png

Папката е в .gitignore (repo-то е public, а картинките са лични).
"""
import os
import sys

from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

import screensaver  # noqa: E402


def import_one(src: str, idx: int) -> str:
    img = Image.open(src).convert("RGB")
    w, h = img.size
    tw, th = screensaver.SCENE_SIZE
    # най-големият 3:2 прозорец по центъра
    if w * th > h * tw:
        cw, ch = h * tw // th, h
    else:
        cw, ch = w, w * th // tw
    left, top = (w - cw) // 2, (h - ch) // 2
    scene = img.crop((left, top, left + cw, top + ch)).resize((tw, th), Image.LANCZOS)
    name = os.path.splitext(os.path.basename(src))[0]
    out = os.path.join(screensaver.SAVER_DIR, f"{idx:02d}_{name}.jpg")
    scene.save(out, format="JPEG", quality=92)
    return out


def main(argv) -> int:
    if not argv:
        print(__doc__)
        return 2
    os.makedirs(screensaver.SAVER_DIR, exist_ok=True)
    start = len(screensaver.scene_paths()) + 1
    for i, src in enumerate(argv):
        print(import_one(src, start + i))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
