#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""下载功能的离线自检（不需要外网、不需要真视频）。

    python tools/test_download.py

做法：在本地起一个 http.server，放一个几 KB 的假 mp4，然后
1. 用 `download()` 直链下载 → 校验字节一致、文件名干净；
2. 校验非法链接会明确报错；
3. 校验「站点页面 + 没有 yt-dlp」时的提示语；
4. 校验后端探测与 `describe()` 字段齐备。
"""

from __future__ import annotations

import functools
import http.server
import shutil
import socket
import sys
import threading
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from videotb.core import download as dl  # noqa: E402
from videotb.core import PipelineError  # noqa: E402

PAYLOAD = b"\x00\x00\x00\x18ftypmp42" + bytes(range(256)) * 8     # 2KB 假 mp4


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _serve(directory: Path, port: int) -> http.server.ThreadingHTTPServer:
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(directory))
    handler.log_message = lambda *a, **k: None          # 别刷屏
    server = http.server.ThreadingHTTPServer(("127.0.0.1", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main() -> int:
    tmp = ROOT / f"_dl_check_{uuid.uuid4().hex[:8]}"
    src_dir = tmp / "srv"
    out_dir = tmp / "out"
    src_dir.mkdir(parents=True)
    (src_dir / "demo clip.mp4").write_bytes(PAYLOAD)

    port = _free_port()
    server = _serve(src_dir, port)
    url = f"http://127.0.0.1:{port}/demo%20clip.mp4"

    checks: list[tuple[str, bool, str]] = []
    progress: list[float] = []

    def report(stage, frac, msg):
        if stage == "download":
            progress.append(frac)

    try:
        result = dl.download(url, out_dir, report=report, title="演示 片段")
        target = Path(result["path"])
        checks.append(("直链下载落盘", target.exists() and target.stat().st_size == len(PAYLOAD),
                       f"{target.name} {target.stat().st_size if target.exists() else 0}B"))
        checks.append(("内容一致", target.read_bytes() == PAYLOAD if target.exists() else False))
        checks.append(("文件名清洗", all(c not in target.name for c in '\\/:*?"<>|'),
                       target.name))
        checks.append(("进度有回调", len(progress) >= 1, f"{len(progress)} 次"))
        checks.append(("后端字段", bool(result.get("backend")), result.get("backend", "")))

        # 非法链接
        try:
            dl.download("ftp://example.com/x.mp4", out_dir)
            checks.append(("非法链接报错", False, "没有报错"))
        except PipelineError as exc:
            checks.append(("非法链接报错", True, str(exc)[:40]))
        except Exception as exc:  # noqa: BLE001
            checks.append(("非法链接报错", False, f"异常类型不对：{exc}"))

        # 空链接
        try:
            dl.download("", out_dir)
            checks.append(("空链接报错", False))
        except PipelineError:
            checks.append(("空链接报错", True))

        info = dl.describe()
        checks.append(("describe 字段", {"backend", "label", "site", "hint"} <= set(info),
                       info.get("label", "")))

        # 站点页面 + 无 yt-dlp：应给出可操作的提示（有 yt-dlp 时跳过这条）
        if not info.get("site"):
            try:
                dl.download("https://www.bilibili.com/video/BV1xx411c7mD", out_dir)
                checks.append(("站点页面提示装 yt-dlp", False, "没有报错"))
            except PipelineError as exc:
                checks.append(("站点页面提示装 yt-dlp", "yt-dlp" in str(exc), str(exc)[:40]))
        else:
            print("  -  站点页面提示：本机已装 yt-dlp，跳过")
    finally:
        server.shutdown()

    failed = 0
    for item in checks:
        name, ok = item[0], bool(item[1])
        detail = item[2] if len(item) > 2 else ""
        print(f"{'[OK]  ' if ok else '[FAIL]'} {name}" + (f" ｜ {detail}" if detail else ""))
        failed += 0 if ok else 1

    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\n{'全部通过' if not failed else f'失败 {failed} 项'}")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
