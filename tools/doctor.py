#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""环境自检：``uv run python tools/doctor.py``。

逐项检查运行所需的外部依赖，并把结论打印成一张表，
方便在跑长任务前先确认「是不是环境问题」。
"""

from __future__ import annotations

import importlib
import shutil
import sys
from pathlib import Path


def _utf8_stdout() -> None:
    """Windows 控制台默认 GBK，这里强制 UTF-8，避免符号字符报编码错。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


_utf8_stdout()

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from videotb.config import APP_DIR, find_ffmpeg, load_settings  # noqa: E402
from videotb.core.workspace import discover  # noqa: E402

OK, WARN, BAD = "✓", "!", "✗"


def line(status: str, name: str, detail: str = "") -> None:
    print(f"  {status}  {name:<22}{detail}")


def main() -> int:
    print("=" * 66)
    print(" videotb 环境自检")
    print("=" * 66)

    line(OK, "Python", sys.version.split()[0])

    modules = [
        ("torch", "PyTorch（GPU 加速）"),
        ("whisper", "openai-whisper（转写）"),
        ("cv2", "opencv（抽帧）"),
        ("tqdm", "tqdm（进度条）"),
    ]
    missing = []
    for mod, label in modules:
        try:
            m = importlib.import_module(mod)
            version = getattr(m, "__version__", "")
            line(OK, label, str(version))
        except Exception as exc:  # noqa: BLE001
            missing.append(mod)
            line(BAD, label, f"{type(exc).__name__}")

    try:
        import torch  # noqa: PLC0415

        if torch.cuda.is_available():
            line(OK, "CUDA", torch.cuda.get_device_name(0))
        else:
            line(WARN, "CUDA", "不可用，将使用 CPU（速度慢但能跑）")
    except Exception:  # noqa: BLE001
        line(WARN, "CUDA", "没有 torch，无法判断")

    settings = load_settings()
    ff = find_ffmpeg(settings.ffmpeg or None)
    if ff:
        line(OK, "ffmpeg", str(ff))
    else:
        line(BAD, "ffmpeg", "未找到，抽音频会失败；在界面「环境与高级」里指定路径")

    line(OK if APP_DIR.parent.exists() else BAD, "项目根目录", str(ROOT))
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        probe = APP_DIR / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        line(OK, "配置可写", str(APP_DIR))
    except OSError as exc:
        line(BAD, "配置可写", str(exc))

    workspaces = discover(ROOT)
    line(OK, "已有工作区", f"{len(workspaces)} 个")

    # 大模型 API：连不上只提示，不影响转写/抽帧
    try:
        from videotb.core.llm import LLMClient  # noqa: PLC0415

        cfg = settings.llm()
        client = LLMClient(cfg)
        models = client.list_models()
        if models and cfg.model not in models:
            line(WARN, "报告 API", f"{cfg.model} 不在模型列表里（{len(models)} 个可用）")
        else:
            line(OK, "报告 API", f"{cfg.model} @ {cfg.base_url}")
    except Exception as exc:  # noqa: BLE001
        line(WARN, "报告 API", f"{type(exc).__name__}：{str(exc)[:60]}")

    free = shutil.disk_usage(ROOT).free / 1e9
    line(OK if free > 2 else WARN, "磁盘剩余", f"{free:.1f} GB")

    print("-" * 66)
    if missing:
        print(f"缺少依赖：{' '.join(missing)}")
        print("安装：uv sync --locked --extra notebook")
        return 1
    print("环境就绪。启动界面：uv run --locked python app.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
