#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""兼容入口：保留旧的命令行用法。

旧：
    python video_to_textbook.py --video "P26.mp4" --out "output_P26"

现在等价于：
    python app.py run --video "P26.mp4" --out "output_P26"

真正的实现在 ``src/videotb/``，本文件只做参数透传（旧参数名全部保留）。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from videotb.cli import main  # noqa: E402

if __name__ == "__main__":
    argv = sys.argv[1:]
    if not argv or argv[0] not in ("run", "serve", "list", "rough"):
        argv = ["run", *argv]
    raise SystemExit(main(argv))
