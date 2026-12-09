# -*- coding: utf-8 -*-
"""语音转写：调用 openai-whisper 命令行，并实时把进度解析出来。

旧版直接 subprocess.run，界面期间完全黑屏。这里改为流式读取：
Whisper 每输出一行 ``[00:00:05.000 --> 00:00:09.000] text`` 就更新一次进度，
进度分母取自 wav 时长（标准库 wave 读，不依赖 ffprobe）。

模型文件（``*.pt``）默认落在项目的 ``models/whisper/``（见 ``Settings.whisper_model_dir``），
而不是用户目录里的 ``~/.cache/whisper``——后者在只读沙箱 / 受控账号下常常写不进去。
下载失败时会退回本机已有模型，并把「到底哪一步失败、怎么补救」直接写进报错。
"""

from __future__ import annotations

import io
import os
import re
import shutil
import subprocess
import sys
import wave
from pathlib import Path

from . import Cancelled, PipelineError, ReportFn

_TIME_RE = re.compile(r"\[(\d+):(\d+):(\d+)\.(\d+)\s*-->\s*(\d+):(\d+):(\d+)\.(\d+)\]")

# whisper 包里 name → 权重文件名（见 whisper/__init__.py 的 _MODELS）
MODEL_FILES = {
    "tiny": "tiny.pt", "tiny.en": "tiny.en.pt",
    "base": "base.pt", "base.en": "base.en.pt",
    "small": "small.pt", "small.en": "small.en.pt",
    "medium": "medium.pt", "medium.en": "medium.en.pt",
    "large": "large-v3.pt", "large-v1": "large-v1.pt",
    "large-v2": "large-v2.pt", "large-v3": "large-v3.pt",
    "turbo": "large-v3-turbo.pt",
}
# 下载失败时按这个顺序找本机已有的替代模型（越靠前越好）
FALLBACK_ORDER = ("turbo", "large-v3", "large-v2", "large", "medium", "small", "base", "tiny")
_DOWNLOAD_HINTS = ("permission denied", "errno 13", "access is denied", "urlopen",
                   "download", "http error", "connection", "timed out", "ssl", "proxy")


def _wav_duration(path: Path) -> float:
    try:
        with wave.open(str(path), "rb") as f:
            return f.getnframes() / float(f.getframerate() or 1)
    except (OSError, wave.Error, EOFError):
        return 0.0


def resolve_device(prefer: str = "auto") -> tuple[str, bool]:
    """返回 (device, fp16)。auto 时优先 cuda。"""
    if prefer in ("cpu", "cuda"):
        return prefer, prefer == "cuda"
    try:
        import torch  # noqa: PLC0415 - 延迟导入，没有 torch 也能跑「复用字幕」流程

        if torch.cuda.is_available():
            return "cuda", True
    except Exception:  # noqa: BLE001
        pass
    return "cpu", False


# ---------------------------------------------------------------- 模型文件


def model_filename(name: str) -> str:
    return MODEL_FILES.get(name, f"{name}.pt")


def model_dirs(extra: Path | None = None) -> list[Path]:
    dirs: list[Path] = []
    if extra:
        dirs.append(Path(extra))
    try:
        from ..config import load_settings  # noqa: PLC0415

        dirs.append(Path(load_settings().whisper_model_dir_path()))
    except Exception:  # noqa: BLE001
        pass
    dirs.append(Path.home() / ".cache" / "whisper")
    seen: list[Path] = []
    for d in dirs:
        if d not in seen:
            seen.append(d)
    return seen


def find_local_models(extra: Path | None = None, *, complete_only: bool = True) -> dict[str, Path]:
    """扫一遍已知目录，返回 {模型名: 权重路径}。

    ``complete_only=False`` 时把没下完的残片也列出来（用来解释「为什么不能用」）。
    """
    by_file = {v: k for k, v in MODEL_FILES.items()}
    found: dict[str, Path] = {}
    for folder in model_dirs(extra):
        if not folder.is_dir():
            continue
        try:
            entries = sorted(folder.glob("*.pt"))
        except OSError:
            continue
        for path in entries:
            name = by_file.get(path.name, path.stem)
            if complete_only and not is_complete(path, name):
                continue
            found.setdefault(name, path)
    return found


def _looks_like_download_failure(tail: list[str]) -> bool:
    text = " ".join(tail).lower()
    return any(hint in text for hint in _DOWNLOAD_HINTS)


def pick_fallback(model_name: str, local: dict[str, Path]) -> str | None:
    """下载失败时挑一个本机已经有的模型（越大越好），没有就返回 None。"""
    return next((m for m in FALLBACK_ORDER if m in local and m != model_name), None)


MIN_MODEL_BYTES = 5 * 1024 * 1024     # 兜底下限（未知模型）
# 各模型完整权重的下限（约 90% 的真实体积）：比这还小基本就是没下完的残片。
# 真实体积：tiny≈75M、base≈142M、small≈461M、medium≈1.5G、large≈2.9G、turbo≈1.5G。
MODEL_MIN_BYTES = {
    "tiny": 70_000_000, "base": 130_000_000, "small": 420_000_000,
    "medium": 1_400_000_000, "turbo": 1_400_000_000,
    "large": 2_600_000_000, "large-v1": 2_600_000_000,
    "large-v2": 2_600_000_000, "large-v3": 2_600_000_000,
}


def min_bytes_for(name: str) -> int:
    return MODEL_MIN_BYTES.get(name) or MODEL_MIN_BYTES.get(name.split(".")[0], MIN_MODEL_BYTES)


def is_complete(path: Path, name: str) -> bool:
    """权重看起来是不是「下完了」（防止拿半截文件去加载）。"""
    try:
        return Path(path).stat().st_size >= min_bytes_for(name)
    except OSError:
        return False


def ensure_local_model(model_name: str, target_dir: Path | None,
                       local: dict[str, Path]) -> Path | None:
    """把本机已有的权重「接」到目标目录里，避免换个 model_dir 就重新下载 GB 级文件。

    优先硬链接（同盘瞬间完成、不占额外空间），失败再退回复制。
    """
    if target_dir is None:
        return None
    target_dir = Path(target_dir)
    dest = target_dir / model_filename(model_name)
    if dest.exists() and is_complete(dest, model_name):
        return dest
    src = local.get(model_name)
    if not src or not src.exists() or not is_complete(src, model_name):
        return None
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            dest.unlink()
        try:
            os.link(src, dest)
        except OSError:
            shutil.copy2(src, dest)
    except OSError:
        return None
    return dest if dest.exists() else None


def prune_partials(folder: Path | None) -> list[str]:
    """清掉下载中断留下的残片（whisper 会直接写最终文件名）。"""
    if folder is None:
        return []
    removed: list[str] = []
    try:
        for path in Path(folder).glob("*.pt"):
            name = path.stem
            try:
                if not is_complete(path, name):
                    path.unlink()
                    removed.append(path.name)
            except OSError:
                continue
    except OSError:
        return removed
    return removed


# ---------------------------------------------------------------- 子进程


def _run_once(cmd: list[str], out_dir: Path, total: float, txt_path: Path,
              report: ReportFn | None, cancelled) -> tuple[int, list[str]]:
    kwargs: dict = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=False, **kwargs)

    tail: list[str] = []
    seen_chars = 0
    buf = ""
    last_frac = 0.0
    assert proc.stdout is not None
    stream = io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace", newline="")
    try:
        while True:
            if cancelled is not None and cancelled():
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                raise Cancelled("转写被取消")
            chunk = stream.read(1)
            if chunk == "":
                if proc.poll() is not None:
                    break
                continue
            if chunk in "\r\n":
                line = buf.strip()
                buf = ""
                if not line:
                    continue
                tail.append(line)
                if len(tail) > 60:
                    del tail[: len(tail) - 60]
                match = _TIME_RE.search(line)
                if match and total > 0:
                    h, m, s = int(match.group(5)), int(match.group(6)), int(match.group(7))
                    end = h * 3600 + m * 60 + s
                    frac = max(0.0, min(0.99, end / total))
                    if frac > last_frac + 0.005:
                        last_frac = frac
                        if report:
                            report("transcribe", frac, f"转写进度 {frac * 100:.0f}%  ·  {line[:70]}")
                else:
                    seen_chars += len(line)
                    if report and (seen_chars % 40 < len(line)):
                        report("transcribe", min(0.95, last_frac + 0.02), line[-100:])
            else:
                buf += chunk
    finally:
        try:
            stream.close()
        except Exception:  # noqa: BLE001
            pass

    return proc.wait(), tail


def _failure_hint(model_name: str, model_dir: Path | None, tail: list[str],
                  local: dict[str, Path], out_dir: Path,
                  broken: dict[str, Path] | None = None) -> str:
    """把 whisper 的 traceback 翻译成「下一步该做什么」。"""
    targets = model_dirs(model_dir)
    where = str(targets[0]) if targets else model_dir or "（未知）"
    weight = model_filename(model_name)
    lines = [f"Whisper 没跑起来：模型 {model_name}（{weight}）没能就绪。"]

    if _looks_like_download_failure(tail):
        lines.append(f"它想把权重下到 {where}，但被系统拒绝了（常见于只读目录 / 受限账号）。")
        lines.append("三个办法，任选一个：")
        lines.append(f"  ① 在「高级 → 转写 → 模型目录」指一个可写目录（默认已是 <项目>/models/whisper）；")
        lines.append(f"  ② 换个更小的模型（--whisper-model small / base）；")
        lines.append(f"  ③ 手动把 {weight} 放进 {where}，之后就不再下载。")
    else:
        lines.append("下面这段是 Whisper 自己输出的最后几行，先看它提到了什么：")

    if local:
        names = "、".join(f"{k}" for k in FALLBACK_ORDER if k in local)
        lines.append(f"本机已有的模型：{names or '、'.join(sorted(local))}"
                     f"（{', '.join(str(p.parent) for p in list(local.values())[:2])}）")
        lines.append("用已有模型直接跑：--whisper-model " + next(
            (m for m in FALLBACK_ORDER if m in local), sorted(local)[0]))
    else:
        lines.append(f"当前没有任何可用的本地权重（找过：{'；'.join(str(d) for d in targets)}）。")

    if broken:
        lines.append("这些文件看着没下完，已当作不可用：")
        for name, path in broken.items():
            try:
                size = path.stat().st_size / 1048576
            except OSError:
                size = 0
            lines.append(f"  {path.name}（{size:.0f} MB，至少需要 "
                         f"{min_bytes_for(name) / 1048576:.0f} MB）")

    if tail:
        lines.append("最后输出：")
        for line in tail[-6:]:
            lines.append("  " + line[:160])
    lines.append(f"输出目录：{out_dir}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 主流程


def transcribe(
    audio_path: Path,
    out_dir: Path,
    *,
    model_name: str = "small",
    device: str = "auto",
    language: str = "Chinese",
    model_dir: Path | None = None,
    report: ReportFn | None = None,
    cancelled=None,
    evidence: dict | None = None,
) -> Path:
    """转写音频，返回生成的 txt 路径。输出 txt/srt/vtt/json/tsv 全部到 out_dir。"""
    audio_path = Path(audio_path)
    if not audio_path.exists():
        raise PipelineError(f"音频不存在：{audio_path}")
    out_dir.mkdir(parents=True, exist_ok=True)

    dev, fp16 = resolve_device(device)
    total = _wav_duration(audio_path)

    # 模型目录先建好：写不进去就别等 whisper 跑到一半再报 Errno 13
    target_dir = Path(model_dir) if model_dir else None
    if target_dir is not None:
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise PipelineError(
                f"模型目录不可写：{target_dir}（{exc}）。换一个可写目录再试，"
                f"或把 {model_filename(model_name)} 手动放进去。") from exc

    local = find_local_models(target_dir)
    all_local = find_local_models(target_dir, complete_only=False)
    broken = {k: v for k, v in all_local.items() if k not in local}
    txt_path = out_dir / f"{audio_path.stem}.txt"
    suffixes = (".txt", ".srt", ".vtt", ".json", ".tsv")
    old_mtimes = {}
    for suffix in suffixes:
        old = out_dir / f"{audio_path.stem}{suffix}"
        if old.exists():
            try:
                old_mtimes[old] = old.stat().st_mtime
            except OSError:
                pass

    def build_cmd(name: str) -> list[str]:
        cmd = [
            sys.executable, "-m", "whisper", str(audio_path),
            "--language", language,
            "--model", name,
            "--device", dev,
            "--fp16", "True" if fp16 else "False",
            "--output_dir", str(out_dir),
            "--output_format", "all",
            "--verbose", "False",
        ]
        if target_dir is not None:
            cmd += ["--model_dir", str(target_dir)]
        return cmd

    def say(msg: str) -> None:
        if report:
            report("transcribe", 0.01, msg)

    say(f"Whisper {model_name} / {dev} / fp16={str(fp16).lower()}")
    if model_name in broken:
        size_mb = broken[model_name].stat().st_size / 1048576
        say(f"注意：{broken[model_name].name} 只有 {size_mb:.0f} MB，像是没下完，先尝试重新获取")
    if model_name not in local and model_name not in broken:
        spare = next((m for m in FALLBACK_ORDER if m in local), "")
        say(f"本地还没有 {model_name}，需要先下载（首次会慢）"
            + (f"；下不动会自动退回已有模型 {spare}" if spare else ""))
    linked = ensure_local_model(model_name, target_dir, local)
    if linked is not None:
        say(f"复用本机已有权重：{linked}")
    elif model_name in local:
        say(f"本机已有该模型：{local[model_name]}（复制到模型目录后使用）")
    code, tail = _run_once(build_cmd(model_name), out_dir, total, txt_path, report, cancelled)

    # 下载被拒 / 没网：清残片、退回本机已有的模型，别让用户卡在这一步
    if code != 0 and not txt_path.exists() and _looks_like_download_failure(tail):
        removed = prune_partials(target_dir)
        if removed:
            say(f"清理没下完的残片：{'、'.join(removed)}")
        alt = pick_fallback(model_name, local)
        if alt:
            say(f"模型 {model_name} 没能下载，改用本机已有模型 {alt}")
            ensure_local_model(alt, target_dir, local)
            code, tail = _run_once(build_cmd(alt), out_dir, total, txt_path, report, cancelled)
            if code == 0 and txt_path.exists() and txt_path.stat().st_size > 0:
                model_name = alt

    if code != 0:
        raise PipelineError(_failure_hint(model_name, target_dir, tail, local, out_dir, broken))
    # 旧 txt 的 mtime 没变，说明本轮没有产出；保留旧版但明确失败。
    old_txt_mtime = old_mtimes.get(txt_path)
    if txt_path.exists() and old_txt_mtime is not None:
        try:
            if txt_path.stat().st_mtime <= old_txt_mtime:
                raise PipelineError(f"本轮没有生成新的转写输出（保留旧版）：{txt_path}")
        except OSError:
            pass
    if not txt_path.exists() or txt_path.stat().st_size == 0:
        raise PipelineError(f"没找到本轮生成的非空转写输出：{txt_path}")

    # 本轮成功后才清理未被覆盖的旧同名字幕，失败时上一版仍然保留。
    for old, old_mtime in old_mtimes.items():
        try:
            if old != txt_path and old.exists() and old.stat().st_mtime <= old_mtime:
                old.unlink()
        except OSError:
            pass

    if report:
        report("transcribe", 1.0, f"转写完成：{txt_path.name}")
    if evidence is not None:
        from .preprocess import asr_configuration

        evidence.update(asr_configuration(model_name, dev, language, target_dir))
    return txt_path
