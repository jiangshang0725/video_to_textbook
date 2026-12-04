# -*- coding: utf-8 -*-
"""画面文字提取（OCR）：把截图里印着的字读出来，作为「画面事实层」。

为什么值得单独做一层：教学视频的画面大多是幻灯片/代码/图表，公式和数字就在像素里。
纯文本大模型看不到图，只能靠猜；而 OCR 拿到的是**原文**，比让多模态模型转述更准、更便宜。

后端按可用性自动选择（都失败则返回空，报告退回「只用时间戳」的保守图注）：
    windows   Windows 10/11 自带 Windows.Media.Ocr（经 PowerShell 调用，零依赖）
    rapidocr  pip install rapidocr-onnxruntime（跨平台、离线）
    tesseract 本机装了 tesseract 命令行
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path

from . import Cancelled, ReportFn

_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff，。、；：！？（）“”])[ \t]+(?=[\u4e00-\u9fff，。、；：！？（）“”])")
_MULTI_SPACE = re.compile(r"[ \t]{2,}")
_WIN_PS = Path("C:/Windows/System32/WindowsPowerShell/v1.0/powershell.exe")
_SCRIPT = Path(__file__).resolve().parent / "win_ocr.ps1"


def normalize(text: str) -> str:
    """Windows OCR 会在汉字之间插空格（"规 律 ， 第 1 版"），这里压回去。"""
    if not text:
        return ""
    text = _CJK_SPACE.sub("", text)
    text = _MULTI_SPACE.sub(" ", text)
    return text.strip()


# ---------------------------------------------------------------- 后端探测


def _has_windows_ocr() -> bool:
    return sys.platform == "win32" and _WIN_PS.exists() and _SCRIPT.exists()


def _has_rapidocr() -> bool:
    try:
        import rapidocr_onnxruntime  # noqa: F401,PLC0415

        return True
    except Exception:  # noqa: BLE001
        return False


def _has_tesseract() -> bool:
    try:
        import shutil  # noqa: PLC0415

        return shutil.which("tesseract") is not None
    except Exception:  # noqa: BLE001
        return False


def available_engines() -> list[str]:
    engines = []
    if _has_windows_ocr():
        engines.append("windows")
    if _has_rapidocr():
        engines.append("rapidocr")
    if _has_tesseract():
        engines.append("tesseract")
    return engines


def describe() -> dict:
    engines = available_engines()
    return {
        "engines": engines,
        "default": engines[0] if engines else "",
        "windows_langs": _windows_langs() if "windows" in engines else [],
        "hint": "" if engines else "没有可用的 OCR 后端；可安装 Windows 中文语言包或 pip install rapidocr-onnxruntime",
    }


def _windows_langs() -> list[str]:
    try:
        out = subprocess.run(
            [str(_WIN_PS), "-NoProfile", "-Command",
             "$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime];"
             "[Windows.Media.Ocr.OcrEngine]::AvailableRecognizerLanguages|%{$_.LanguageTag}"],
            capture_output=True, text=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return [ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()]
    except (OSError, subprocess.SubprocessError):
        return []


# ---------------------------------------------------------------- 具体后端


def _ocr_windows(image: Path, lang: str = "") -> tuple[list[str], str]:
    # Windows OCR 要求绝对路径 + 反斜杠，相对路径或正斜杠会报 E_INVALIDARG
    image_path = Path(image).resolve()
    cmd = [str(_WIN_PS), "-NoProfile", "-ExecutionPolicy", "Bypass",
           "-File", str(_SCRIPT), "-ImagePath", str(image_path)]
    if lang:
        cmd += ["-Lang", lang]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = (proc.stdout or "").strip()
    if not raw:
        raise RuntimeError((proc.stderr or "Windows OCR 没有输出").strip()[:200])
    data = json.loads(raw.splitlines()[-1])
    if not data.get("ok"):
        raise RuntimeError(str(data.get("error") or "Windows OCR 失败")[:200])
    return [normalize(ln) for ln in data.get("lines") or [] if normalize(ln)], str(data.get("lang") or "")


def _ocr_rapidocr(image: Path, lang: str = "") -> tuple[list[str], str]:
    from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415

    engine = RapidOCR()
    result, _ = engine(str(image))
    lines = [normalize(item[1]) for item in (result or []) if len(item) > 1]
    return [ln for ln in lines if ln], "rapidocr"


def _ocr_tesseract(image: Path, lang: str = "") -> tuple[list[str], str]:
    langs = lang or "chi_sim+eng"
    proc = subprocess.run(
        ["tesseract", str(image), "stdout", "-l", langs],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    lines = [normalize(ln) for ln in (proc.stdout or "").splitlines()]
    return [ln for ln in lines if ln], langs


# ---------------------------------------------------------------- 对外接口


def ocr_image(image: Path, *, engine: str = "auto", lang: str = "") -> dict:
    """识别单张图，返回 {ok, text, lines, engine, ms, error}。"""
    image = Path(image).resolve()
    started = time.time()
    order = [engine] if engine and engine != "auto" else available_engines()
    if not order:
        return {"ok": False, "text": "", "lines": [], "engine": "", "ms": 0,
                "error": "没有可用的 OCR 后端"}

    last_error = ""
    for name in order:
        try:
            if name == "windows":
                lines, used = _ocr_windows(image, lang)
            elif name == "rapidocr":
                lines, used = _ocr_rapidocr(image, lang)
            elif name == "tesseract":
                lines, used = _ocr_tesseract(image, lang)
            else:
                continue
            text = " ".join(lines).strip()
            return {"ok": True, "text": text, "lines": lines, "engine": used,
                    "ms": int((time.time() - started) * 1000), "error": ""}
        except Exception as exc:  # noqa: BLE001 - 后端坏了就换下一个
            last_error = f"{name}: {type(exc).__name__}: {exc}"
            continue

    return {"ok": False, "text": "", "lines": [], "engine": "", 
            "ms": int((time.time() - started) * 1000), "error": last_error[:200]}


def cache_dir(frames_dir: Path) -> Path:
    return Path(frames_dir) / "_ocr"


def read_cache(frames_dir: Path, name: str) -> str | None:
    path = cache_dir(frames_dir) / f"{Path(name).stem}.txt"
    if path.exists():
        try:
            return path.read_text(encoding="utf-8")
        except OSError:
            return None
    return None


def write_cache(frames_dir: Path, name: str, text: str) -> None:
    target = cache_dir(frames_dir)
    try:
        target.mkdir(parents=True, exist_ok=True)
        (target / f"{Path(name).stem}.txt").write_text(text, encoding="utf-8")
    except OSError:
        pass


def ocr_frames(
    frame_items: list[dict],
    frames_dir: Path,
    *,
    engine: str = "auto",
    lang: str = "",
    max_chars: int = 600,
    report: ReportFn | None = None,
    cancelled=None,
) -> tuple[dict[str, str], str]:
    """对一批截图做 OCR，返回 ({文件名: 文字}, 实际使用的后端)。

    结果按文件缓存（``frames/_ocr/<name>.txt``），重复跑不再耗时。
    """
    out: dict[str, str] = {}
    used_engine = ""
    if not frame_items:
        return out, used_engine
    total = len(frame_items)
    for i, item in enumerate(frame_items, start=1):
        if cancelled is not None and cancelled():
            raise Cancelled("OCR 被取消")
        name = item["name"]
        cached = read_cache(frames_dir, name)
        if cached is not None:
            out[name] = cached
            used_engine = used_engine or "cache"
            continue
        text = ""
        try:
            result = ocr_image(frames_dir / name, engine=engine, lang=lang)
            text = (result.get("text") or "")[:max_chars]
            if result.get("engine") and not used_engine:
                used_engine = str(result["engine"])
        except Exception as exc:  # noqa: BLE001
            if report:
                report("ocr", i / total, f"OCR 失败 {name}: {exc}")
        write_cache(frames_dir, name, text)
        out[name] = text
        if report:
            preview = text[:40] or "（无文字）"
            report("ocr", i / total, f"OCR {i}/{total} · {name} · {preview}")
    return out, used_engine
