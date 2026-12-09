# -*- coding: utf-8 -*-
"""媒体处理：视频探测、音频抽取（ffmpeg）。

相比旧版：
- ffmpeg 不再是模块级硬编码路径，先通过 config.find_ffmpeg 探测，失败给可执行提示。
- 出错时抛 PipelineError，附带 ffmpeg 的 stderr 尾部，方便界面上直接看到原因。
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from pathlib import Path

from ..config import find_ffmpeg
from . import Cancelled, PipelineError, ReportFn

_CREATE_NO_WINDOW = 0x08000000  # subprocess.CREATE_NO_WINDOW，避免 Windows 弹黑框


def _run(cmd: list[str], *, desc: str, cancelled=None) -> subprocess.CompletedProcess:
    kwargs: dict = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    with tempfile.TemporaryFile() as err_file:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=err_file, **kwargs)
        while proc.poll() is None:
            if cancelled is not None and cancelled():
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise Cancelled(f"{desc}被取消")
            time.sleep(0.1)
        err_file.seek(0)
        stderr = err_file.read().decode("utf-8", errors="ignore")
    if proc.returncode != 0:
        tail = stderr.strip().splitlines()[-6:]
        raise PipelineError(f"{desc}失败：" + " / ".join(tail))
    return subprocess.CompletedProcess(cmd, proc.returncode, "", stderr)


def probe_video(video: Path, ffmpeg: Path | None = None) -> dict:
    """读取时长/分辨率。只用 ffmpeg -i 的 stderr，不额外依赖 ffprobe。"""
    video = Path(video)
    if not video.exists():
        raise PipelineError(f"视频不存在：{video}")
    ff = ffmpeg or find_ffmpeg()
    if ff is None:
        raise PipelineError("没有找到 ffmpeg，请在界面「环境」里指定 ffmpeg 路径，或安装后加入 PATH。")

    kwargs: dict = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = _CREATE_NO_WINDOW
    proc = subprocess.run(
        [str(ff), "-hide_banner", "-i", str(video)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="ignore",
        **kwargs,
    )
    text = proc.stderr or ""
    duration = 0.0
    resolution = ""
    has_video = False
    has_audio = False
    for line in text.splitlines():
        if "Duration:" in line:
            try:
                seg = line.split("Duration:")[1].split(",")[0].strip()
                h, m, s = seg.split(":")
                duration = int(h) * 3600 + int(m) * 60 + float(s)
            except (IndexError, ValueError):
                pass
        if "Video:" in line:
            has_video = True
            if not resolution:
                for token in line.replace(",", " ").split():
                    if token.count("x") == 1 and token.replace("x", "").isdigit():
                        resolution = token
                        break
        if "Audio:" in line:
            has_audio = True
    if not has_video and not has_audio:
        raise PipelineError(f"文件没有可识别的视频或音轨：{video}")
    return {
        "path": str(video),
        "name": video.name,
        "size": video.stat().st_size,
        "duration": round(duration, 2),
        "resolution": resolution,
        # 纯音频（wav/mp3/m4a）也要能跑：转写没问题，抽帧会自动跳过
        "has_video": has_video,
        "has_audio": has_audio,
        "kind": "video" if has_video else ("audio" if has_audio else "unknown"),
    }


def extract_audio(video: Path, audio_path: Path, *, report: ReportFn | None = None,
                  ffmpeg: Path | None = None, cancelled=None) -> Path:
    """抽取 16k 单声道 wav。"""
    ff = ffmpeg or find_ffmpeg()
    if ff is None:
        raise PipelineError("没有找到 ffmpeg，请在界面「环境」里指定 ffmpeg 路径，或安装后加入 PATH。")
    audio_path.parent.mkdir(parents=True, exist_ok=True)
    if report:
        report("audio", 0.02, f"抽取音频 → {audio_path.name}")
    part = audio_path.with_name(audio_path.stem + ".part.wav")
    try:
        _run(
            [str(ff), "-y", "-i", str(video), "-vn", "-acodec", "pcm_s16le",
             "-ar", "16000", "-ac", "1", str(part)],
            desc="抽取音频", cancelled=cancelled,
        )
        if not part.exists() or part.stat().st_size <= 44:
            raise PipelineError(f"音频没有生成：{audio_path}")
        os.replace(part, audio_path)
    finally:
        part.unlink(missing_ok=True)
    if not audio_path.exists():
        raise PipelineError(f"音频没有生成：{audio_path}")
    if report:
        report("audio", 0.10, f"音频完成（{audio_path.stat().st_size / 1e6:.1f} MB）")
    return audio_path


def dump_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
