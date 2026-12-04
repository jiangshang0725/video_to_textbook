# -*- coding: utf-8 -*-
"""Windows 原生选择框：让「浏览…」弹系统对话框，而不是网页里自己画的列表。

为什么不用 ``<input type="file">``：浏览器的文件选择只给出文件内容，**拿不到真实路径**，
而这条流水线要的恰恰是本机绝对路径（ffmpeg 直接读）。所以对话框在**服务端**这一侧弹：
服务进程和用户在同一台机器上，选完把路径回传给前端。

实现：PowerShell + WinForms（所有 Windows 都有）。不可用（纯命令行服务器 / 无桌面会话）
就返回 ``fallback: True``，前端继续用内置浏览器或手填路径。

模板刻意不用 ``str.format``：PowerShell 脚本里到处是 ``{}``，格式化会当场炸掉。
"""

from __future__ import annotations

import base64
import shutil
import subprocess
import sys
from pathlib import Path

FILTERS = {
    "video": ("视频文件|*.mp4;*.mkv;*.flv;*.mov;*.avi;*.webm;*.ts;*.m4v;*.mpg;*.mpeg"
              "|音频文件|*.wav;*.mp3;*.m4a;*.aac;*.flac;*.ogg"
              "|媒体文件|*.mp4;*.mkv;*.flv;*.mov;*.avi;*.webm;*.ts;*.m4v;*.mpg;*.mpeg;"
              "*.wav;*.mp3;*.m4a;*.aac;*.flac;*.ogg"
              "|所有文件|*.*"),
    "audio": "音频文件|*.wav;*.mp3;*.m4a;*.aac;*.flac;*.ogg;*.opus|所有文件|*.*",
    "subtitle": "字幕文件|*.srt;*.vtt;*.txt;*.json;*.ass;*.ssa|所有文件|*.*",
    "any": "所有文件|*.*",
}
TITLES = {
    "video": "选择视频或音频文件",
    "audio": "选择音频文件",
    "subtitle": "选择字幕文件（.srt / .vtt / .txt）",
    "any": "选择文件",
    "dir": "选择文件夹",
}

_NO_GUI = "__NO_GUI__"

_PS_HEAD = r"""
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
# 无桌面会话（服务 / 远程无人值守 / 无窗口站）里 ShowDialog 会一直挂着，
# 前端就会永远转圈。这里先快速失败，让界面退回内置浏览器或手填路径。
if (-not [System.Environment]::UserInteractive) {
  [Console]::Error.WriteLine('__NO_GUI__ 当前会话没有可用的图形桌面')
  exit 3
}
try {
  Add-Type -AssemblyName System.Windows.Forms | Out-Null
} catch {
  [Console]::Error.WriteLine('__NO_GUI__ 无法加载 WinForms：' + $_.Exception.Message)
  exit 3
}
[System.Windows.Forms.Application]::EnableVisualStyles()
"""

_PS_FILE = r"""
$dlg = New-Object System.Windows.Forms.OpenFileDialog
$dlg.Title = '__TITLE__'
$dlg.Filter = '__FILTER__'
$dlg.Multiselect = $false
$dlg.CheckFileExists = $true
__INITIAL__
if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.FileName }
"""

_PS_DIR = r"""
$dlg = New-Object System.Windows.Forms.FolderBrowserDialog
$dlg.Description = '__TITLE__'
$dlg.ShowNewFolderButton = $true
__INITIAL__
if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $dlg.SelectedPath }
"""


def _ps_quote(text: str) -> str:
    return str(text).replace("'", "''")


def _powershell() -> str:
    return shutil.which("powershell") or shutil.which("pwsh") or ""


def available() -> bool:
    return bool(_powershell()) and sys.platform.startswith("win")


def build_script(kind: str = "video", start: str = "") -> str:
    """拼出要交给 powershell 的脚本（单独抽出来，方便测试只做语法检查、不真弹窗）。"""
    kind = kind if kind in TITLES else "video"
    initial = ""
    start_path = Path(start).expanduser() if start else None
    if start_path:
        folder = start_path if start_path.is_dir() else start_path.parent
        if folder.exists():
            initial = "$dlg.InitialDirectory = '" + _ps_quote(str(folder)) + "'"
    if kind == "dir":
        body = (_PS_DIR.replace("__TITLE__", _ps_quote(TITLES[kind]))
                .replace("__INITIAL__", initial))
    else:
        body = (_PS_FILE.replace("__TITLE__", _ps_quote(TITLES[kind]))
                .replace("__FILTER__", _ps_quote(FILTERS.get(kind, FILTERS["any"])))
                .replace("__INITIAL__", initial))
    return _PS_HEAD + body


def _clean_err(text: str) -> str:
    """去掉 powershell 的 CLIXML 噪声，只留人话。"""
    lines = []
    for line in (text or "").splitlines():
        low = line.strip()
        if not low or low.startswith("#< CLIXML") or low.startswith("<Objs"):
            continue
        lines.append(low)
    return lines[-1] if lines else ""


def _run_ps(script: str, timeout: float) -> tuple[int, str, str]:
    exe = _powershell()
    if not exe:
        return -1, "", "找不到 powershell"
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    kwargs: dict = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        proc = subprocess.run([exe, "-NoProfile", "-STA", "-EncodedCommand", encoded],
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, **kwargs)
    except subprocess.TimeoutExpired:
        return -2, "", "对话框等待超时（可以先在输入框里直接粘贴路径）"
    except OSError as exc:
        return -1, "", f"调用 powershell 失败：{exc}"
    return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()


def pick(kind: str = "video", start: str = "", *, timeout: float = 300.0) -> dict:
    """弹原生对话框，返回 {ok, path} 或 {ok: False, error, fallback}。"""
    kind = kind if kind in TITLES else "video"
    if not available():
        return {"ok": False, "fallback": True,
                "error": "这台机器上没有可用的图形对话框（非 Windows 或无 powershell），"
                         "请直接用输入框粘贴路径"}
    code, out, err = _run_ps(build_script(kind, start), timeout)
    if _NO_GUI in err:
        # 无桌面 / 加载不到 WinForms：别再让用户等
        detail = _clean_err(err.replace(_NO_GUI, "")).strip() or "当前会话没有可用的图形桌面"
        return {"ok": False, "fallback": True, "error": f"{detail}，请用「内置」浏览或直接粘贴路径"}
    if code != 0:
        return {"ok": False, "fallback": True,
                "error": _clean_err(err) or f"对话框返回 {code}"}

    lines = [line.strip() for line in out.splitlines() if line.strip()]
    path = lines[-1] if lines else ""
    if not path:
        return {"ok": False, "cancelled": True, "error": "已取消"}
    return {"ok": True, "path": path, "kind": kind}
