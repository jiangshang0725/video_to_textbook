#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""videotb 统一入口。

    python app.py               启动 Web UI（默认 127.0.0.1:8765）
    python app.py --port 9000   换端口
    python app.py serve         同默认
    python app.py run           跑流水线（CLI）
    python app.py cli <args>    等价于 python -m videotb <args>
    python app.py list          列出工作区

这样做的原因：项目是「源码直接运行」型仓库，没有装包也能用，
不需要用户先 ``pip install -e .`` 才能 import。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from videotb.cli import main  # noqa: E402


def _normalize(argv: list[str]) -> list[str]:
    """兼容 python app.py --port 9000 / python app.py run --video x.mp4 两种写法。"""
    if not argv:
        return ["serve"]
    commands = ("run", "serve", "list", "rough", "report", "templates",
                "download", "-h", "--help", "--version")
    if argv[0] == "cli":
        return argv[1:]
    if argv[0] in commands:
        return argv
    return ["serve", *argv]


if __name__ == "__main__":
    raise SystemExit(main(_normalize(sys.argv[1:])))
