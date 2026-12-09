# -*- coding: utf-8 -*-
"""视频下载：把链接（B 站 / YouTube / 直链 / HLS）落到本地 ``downloads/``。

三级后端，按可用性自动挑，全部失败才报错：

1. **yt-dlp 模块**（若装进当前环境）：能解析站点页面，进度最准；
2. **yt-dlp 可执行文件**（PATH 上有就行，不用装依赖）：和 1 等价，靠 stdout 百分比报进度；
3. **urllib 直链** / **ffmpeg 拉流**：URL 本身就是 mp4/m4s/webm（或 m3u8/mpd）时直接下，
   不依赖任何第三方工具——B 站页面里的 ``.m4s`` 直链就属于这一档。

设计上只做两件事：**把文件下下来、把标题和路径报回去**；
视频页面的解析、清晰度选择交给 yt-dlp 自己判断（``-f bv*+ba/b`` + 合并成 mp4）。
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import Cancelled, PipelineError, ReportFn

VIDEO_EXTS = {".mp4", ".mkv", ".flv", ".mov", ".webm", ".avi", ".m4v", ".ts", ".m4s"}
STREAM_EXTS = {".m3u8", ".mpd"}
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
BAD_NAME = re.compile(r'[\\/:*?"<>|\r\n\t]+')
PCT = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")


# ---------------------------------------------------------------- 环境探测


def _yt_dlp_module():
    try:
        import yt_dlp  # noqa: PLC0415

        return yt_dlp
    except Exception:  # noqa: BLE001
        return None


def _yt_dlp_exe() -> str:
    return shutil.which("yt-dlp") or shutil.which("yt-dlp.exe") or ""


def backend() -> tuple[str, str]:
    """返回 (kind, detail)：module | exe | ffmpeg | urllib。"""
    if _yt_dlp_module() is not None:
        return "module", sys.executable
    exe = _yt_dlp_exe()
    if exe:
        return "exe", exe
    ff = shutil.which("ffmpeg")
    if ff:
        return "ffmpeg", ff
    return "urllib", ""


def describe() -> dict:
    kind, detail = backend()
    label = {
        "module": "yt-dlp（当前环境已安装）",
        "exe": f"yt-dlp（{Path(detail).name}）",
        "ffmpeg": "ffmpeg 直链 / HLS",
        "urllib": "直链（内置下载器）",
    }.get(kind, kind)
    return {
        "backend": kind,
        "detail": detail,
        "label": label,
        "site": kind in ("module", "exe"),
        "hint": ("支持 B 站 / YouTube 等站点页面与直链" if kind in ("module", "exe")
                 else "只认直链（.mp4/.m4s/.m3u8）；要下站点页面请装 yt-dlp"),
    }


# ---------------------------------------------------------------- 工具函数


def clean_name(text: str, limit: int = 80) -> str:
    name = BAD_NAME.sub(" ", str(text or "")).strip(" .")
    name = re.sub(r"\s+", " ", name)
    return name[:limit] or "video"


def is_stream_url(url: str) -> bool:
    return Path(urllib.parse.urlparse(url).path).suffix.lower() in STREAM_EXTS


def is_direct_media(url: str) -> bool:
    return Path(urllib.parse.urlparse(url).path).suffix.lower() in VIDEO_EXTS


def _default_dir() -> Path:
    from ..config import load_settings  # noqa: PLC0415

    s = load_settings()
    return Path(s.download_dir_path())


# ---------------------------------------------------------------- 三种后端


def _download_direct(url: str, dest_dir: Path, *, report: ReportFn | None,
                     cancelled=None, title: str = "") -> dict:
    """urllib 直连：适合 mp4/m4s/webm 这类真实文件地址。"""
    dest_dir.mkdir(parents=True, exist_ok=True)
    ext = Path(urllib.parse.urlparse(url).path).suffix.lower() or ".mp4"
    name = clean_name(title or Path(urllib.parse.urlparse(url).path).stem) + ext
    target = dest_dir / name
    index = 1
    while target.exists():
        target = dest_dir / f"{Path(name).stem} ({index}){ext}"
        index += 1

    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": url})
    part = target.with_name(target.name + ".part")
    try:
        with urllib.request.urlopen(req, timeout=60) as res:
            total = int(res.headers.get("Content-Length") or 0)
            done = 0
            with part.open("wb") as fh:
                while True:
                    if cancelled is not None and cancelled():
                        raise Cancelled("下载被取消")
                    chunk = res.read(1024 * 256)
                    if not chunk:
                        break
                    fh.write(chunk)
                    done += len(chunk)
                    if report:
                        frac = (done / total) if total else 0.0
                        report("download", min(0.98, frac),
                               f"下载 {done / 1048576:.1f}"
                               + (f"/{total / 1048576:.1f}" if total else "") + " MB")
        if done <= 0:
            raise PipelineError("下载失败：服务器返回空文件")
        if total and done != total:
            raise PipelineError(f"下载不完整：收到 {done}/{total} 字节")
        os.replace(part, target)
    except urllib.error.HTTPError as exc:
        part.unlink(missing_ok=True)
        raise PipelineError(f"下载失败：HTTP {exc.code}（{url[:80]}）") from exc
    except Cancelled:
        part.unlink(missing_ok=True)
        raise
    except Exception:
        part.unlink(missing_ok=True)
        raise
    return {"path": str(target), "title": title or target.stem,
            "backend": "urllib", "size": target.stat().st_size}


def _download_with_module(url: str, dest_dir: Path, *, report: ReportFn | None,
                          cancelled=None, cookies_browser: str = "",
                          max_height: int = 0) -> dict:
    yt_dlp = _yt_dlp_module()
    dest_dir.mkdir(parents=True, exist_ok=True)
    outtmpl = str(dest_dir / "%(title).80B.%(ext)s")
    fmt = (f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b"
           if max_height else "bv*+ba/b")

    def hook(data: dict) -> None:
        if cancelled is not None and cancelled():
            raise Cancelled("下载被取消")
        if not report:
            return
        status = data.get("status")
        if status == "downloading":
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            got = data.get("downloaded_bytes") or 0
            frac = (got / total) if total else 0.0
            report("download", min(0.98, frac),
                   f"下载 {got / 1048576:.1f}"
                   + (f"/{total / 1048576:.1f}" if total else "") + " MB")
        elif status == "finished":
            report("download", 0.98, "下载完成，正在合并…")

    opts = {
        "outtmpl": outtmpl,
        "format": fmt,
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "progress_hooks": [hook],
        "ffmpeg_location": shutil.which("ffmpeg") or None,
        "restrictfilenames": False,
        "windowsfilenames": True,
    }
    if cookies_browser:
        opts["cookiesfrombrowser"] = (cookies_browser,)
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            path = Path(ydl.prepare_filename(info))
    except Cancelled:
        raise
    except PipelineError:
        raise
    except Exception as exc:  # noqa: BLE001
        if cancelled is not None and cancelled():
            raise Cancelled("下载被取消") from exc
        raise PipelineError(f"yt-dlp 下载失败：{str(exc)[:200]}") from exc

    if not path.exists():                       # 合并后扩展名可能变了
        stem = path.with_suffix("")
        found = sorted(dest_dir.glob(stem.name + ".*"))
        if found:
            path = found[0]
    if not path.exists():
        raise PipelineError("yt-dlp 报告成功，但没找到输出文件")
    return {"path": str(path), "title": info.get("title") or path.stem,
            "backend": "yt-dlp", "size": path.stat().st_size}


def _download_with_exe(url: str, exe: str, dest_dir: Path, *, report: ReportFn | None,
                       cancelled=None, cookies_browser: str = "",
                       max_height: int = 0) -> dict:
    dest_dir.mkdir(parents=True, exist_ok=True)
    outtmpl = str(dest_dir / "%(title).80B.%(ext)s")
    fmt = (f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b"
           if max_height else "bv*+ba/b")
    cmd = [exe, "--newline", "--no-playlist", "-f", fmt,
           "--merge-output-format", "mp4", "-o", outtmpl,
           "--print", "after_move:filepath", url]
    if cookies_browser:
        cmd[1:1] = ["--cookies-from-browser", cookies_browser]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, encoding="utf-8", errors="replace",
                                bufsize=1)
    except OSError as exc:
        raise PipelineError(f"调用 yt-dlp 失败：{exc}") from exc

    lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        if not line:
            continue
        lines.append(line)
        if cancelled is not None and cancelled():
            proc.kill()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise Cancelled("下载被取消")
        match = PCT.search(line)
        if match and report:
            report("download", min(0.98, float(match.group(1)) / 100), f"下载 {match.group(1)}%")
    code = proc.wait()
    if code != 0:
        raise PipelineError("yt-dlp 下载失败：" + (lines[-1][:200] if lines else f"退出码 {code}"))

    candidates = [Path(ln) for ln in lines if ln.lower().endswith(tuple(VIDEO_EXTS))]
    path = next((p for p in reversed(candidates) if p.exists()), None)
    if path is None:
        newest = sorted(dest_dir.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
        path = newest[0] if newest else None
    if path is None or not path.exists():
        raise PipelineError("yt-dlp 下载完成，但没找到输出文件")
    return {"path": str(path), "title": path.stem, "backend": "yt-dlp",
            "size": path.stat().st_size}


def _download_with_ffmpeg(url: str, ffmpeg: str, dest_dir: Path, *, report: ReportFn | None,
                          cancelled=None, title: str = "") -> dict:
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / (clean_name(title or "video") + ".mp4")
    index = 1
    while target.exists():
        target = dest_dir / f"{clean_name(title or 'video')} ({index}).mp4"
        index += 1
    if report:
        report("download", 0.05, "用 ffmpeg 拉流…")
    cmd = [ffmpeg, "-y", "-loglevel", "error", "-headers", f"User-Agent: {UA}\r\n",
           "-i", url, "-c", "copy", str(target)]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        raise PipelineError(f"启动 ffmpeg 失败：{exc}") from exc
    while proc.poll() is None:
        if cancelled is not None and cancelled():
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            target.unlink(missing_ok=True)
            raise Cancelled("下载被取消")
        time.sleep(0.2)
    code = proc.returncode
    if code != 0 or not target.exists():
        target.unlink(missing_ok=True)
        raise PipelineError("ffmpeg 拉流失败（m3u8/mpd 可能受防盗链限制）")
    if report:
        report("download", 1.0, "拉流完成")
    return {"path": str(target), "title": title or target.stem, "backend": "ffmpeg",
            "size": target.stat().st_size}


# ---------------------------------------------------------------- 对外入口


def download(url: str, dest_dir: Path | str | None = None, *, report: ReportFn | None = None,
             cancelled=None, cookies_browser: str = "", max_height: int = 0,
             title: str = "") -> dict:
    """下载一个视频，返回 {path, title, backend, size}。"""
    url = (url or "").strip()
    if not url:
        raise PipelineError("没有给下载链接")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise PipelineError(f"只支持 http(s) 链接：{url[:60]}")
    target_dir = Path(dest_dir) if dest_dir else _default_dir()

    kind, detail = backend()
    if report:
        report("download", 0.02, f"使用 {describe()['label']}")

    # 直链 / m3u8：不绕 yt-dlp，少一层依赖
    if is_direct_media(url) or (kind in ("urllib", "ffmpeg") and not describe()["site"]):
        if is_stream_url(url) or (kind == "ffmpeg" and not is_direct_media(url)
                                  and Path(parsed.path).suffix.lower() in STREAM_EXTS):
            return _download_with_ffmpeg(url, detail or shutil.which("ffmpeg") or "ffmpeg",
                                         target_dir, report=report, cancelled=cancelled,
                                         title=title)
        try:
            return _download_direct(url, target_dir, report=report, cancelled=cancelled,
                                    title=title)
        except PipelineError:
            if kind != "ffmpeg":
                raise
            return _download_with_ffmpeg(url, detail, target_dir, report=report,
                                         cancelled=cancelled, title=title)

    if kind == "module":
        return _download_with_module(url, target_dir, report=report, cancelled=cancelled,
                                     cookies_browser=cookies_browser, max_height=max_height)
    if kind == "exe":
        return _download_with_exe(url, detail, target_dir, report=report, cancelled=cancelled,
                                  cookies_browser=cookies_browser, max_height=max_height)
    if kind == "ffmpeg" and is_stream_url(url):
        return _download_with_ffmpeg(url, detail, target_dir, report=report,
                                     cancelled=cancelled, title=title)
    raise PipelineError(
        "这是站点页面链接，需要 yt-dlp：`pip install yt-dlp` 后重试，"
        "或直接粘贴视频直链（.mp4/.m4s/.m3u8）")
