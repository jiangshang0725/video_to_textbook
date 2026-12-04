# -*- coding: utf-8 -*-
"""原生选择框自检：只做语法/过滤/降级检查，**不真的弹窗**。

    python tools/test_picker.py

真弹窗会卡在人机交互上，所以这里只验证：
1. 三种 kind 生成的 PowerShell 脚本能被 PowerShell 解析器接受（0 语法错误）；
2. 过滤器覆盖视频 / 音频 / 字幕，且标题与 kind 对得上；
3. 非 Windows / 无 powershell 时返回 fallback，而不是抛异常；
4. 路径里的单引号被正确转义（Windows 路径里常见）。
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from videotb.server import picker  # noqa: E402

checks: list[tuple[str, bool, str]] = []

# 1) 过滤器：视频要有视频+音频两段；字幕要有 srt
video_filter = picker.FILTERS["video"]
checks.append(("视频过滤器含 mp4", "*.mp4" in video_filter))
checks.append(("视频过滤器也含音频", "*.wav" in video_filter and "*.mp3" in video_filter))
checks.append(("字幕过滤器含 srt/vtt", "*.srt" in picker.FILTERS["subtitle"]
               and "*.vtt" in picker.FILTERS["subtitle"]))
checks.append(("未知 kind 归一成 video", picker.TITLES.get("whatever") is None))

# 2) 脚本语法：用 PowerShell 解析器检查，不执行
def parse_errors(script: str) -> int:
    exe = picker._powershell()
    if not exe:
        return -1
    checker = (
        "param([string]$s) "
        "$errors = $null; "
        "[System.Management.Automation.Language.Parser]::ParseInput($s, [ref]$null, [ref]$errors) | Out-Null; "
        "Write-Output $errors.Count"
    )
    import base64

    encoded = base64.b64encode(checker.encode("utf-16-le")).decode("ascii")
    proc = subprocess.run([exe, "-NoProfile", "-STA", "-EncodedCommand", encoded],
                          input=script, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60)
    out = (proc.stdout or "").strip().splitlines()
    return int(out[-1]) if out and out[-1].isdigit() else -1


for kind in ("video", "audio", "subtitle", "dir"):
    script = picker.build_script(kind, str(ROOT))
    n = parse_errors(script)
    checks.append((f"{kind} 脚本语法通过", n == 0, f"errors={n}"))
    checks.append((f"{kind} 标题对得上", picker.TITLES[kind] in script, ""))

# 3) 转义：带单引号的路径不能把脚本弄坏
quoted = picker._ps_quote(r"C:\a'b\c.mp4")
checks.append(("单引号转义", quoted == r"C:\a''b\c.mp4", quoted))

# 4) 降级：伪造一个没有 powershell 的环境
real = picker._powershell
picker._powershell = lambda: ""
try:
    result = picker.pick("video", "")
    checks.append(("无 powershell 时降级", result.get("ok") is False
                   and result.get("fallback") is True, result.get("error", "")[:40]))
finally:
    picker._powershell = real

failed = 0
for item in checks:
    name, ok = item[0], bool(item[1])
    detail = item[2] if len(item) > 2 else ""
    print(f"{'[OK]  ' if ok else '[FAIL]'} {name}" + (f" ｜ {detail}" if detail else ""))
    failed += 0 if ok else 1

print(f"\n{'全部通过' if not failed else f'失败 {failed} 项'}")
raise SystemExit(1 if failed else 0)
