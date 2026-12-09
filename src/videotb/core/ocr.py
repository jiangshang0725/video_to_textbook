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


def _ocr_windows(image: Path, lang: str = "") -> tuple[list[dict], str]:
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
    if proc.returncode or not raw:
        raise RuntimeError((proc.stderr or "Windows OCR 没有输出").strip()[:200])
    data = json.loads(raw.splitlines()[-1])
    if not data.get("ok"):
        raise RuntimeError(str(data.get("error") or "Windows OCR 失败")[:200])
    return [{"text": ln} for ln in data.get("lines") or []], str(data.get("lang") or "")


_RAPID_ENGINE = None


def _ocr_rapidocr(image: Path, lang: str = "") -> tuple[list[dict], str]:
    global _RAPID_ENGINE
    if _RAPID_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR  # noqa: PLC0415

        _RAPID_ENGINE = RapidOCR()
    result, _ = _RAPID_ENGINE(str(image))
    lines = [{"text": item[1], "polygon": [[max(0.0, float(x)), max(0.0, float(y))]
                                           for x, y in item[0]], "score": float(item[2])}
             for item in (result or [])]
    return lines, ""


def _ocr_tesseract(image: Path, lang: str = "") -> tuple[list[dict], str]:
    langs = lang or "chi_sim+eng"
    proc = subprocess.run(
        ["tesseract", str(image), "stdout", "-l", langs],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode:
        raise RuntimeError((proc.stderr or "Tesseract failed").strip()[:200])
    return [{"text": ln} for ln in (proc.stdout or "").splitlines()], langs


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
            normalized = [text for line in lines if (text := normalize(line["text"]))]
            text = " ".join(normalized).strip()
            return {"ok": True, "text": text, "lines": normalized, "engine": used or name,
                    "raw_lines": lines, "backend": name, "language": used or None,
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
        ok = False
        try:
            result = ocr_image(frames_dir / name, engine=engine, lang=lang)
            ok = bool(result.get("ok"))
            text = (result.get("text") or "")[:max_chars] if ok else ""
            if result.get("engine") and not used_engine:
                used_engine = str(result["engine"])
            if not ok and report:
                report("ocr", i / total,
                       f"OCR 后端失败 {name}: {result.get('error') or '未知错误'}（不缓存，下次重试）")
        except Exception as exc:  # noqa: BLE001
            if report:
                report("ocr", i / total, f"OCR 失败 {name}: {exc}")
        if ok:
            write_cache(frames_dir, name, text)
        out[name] = text
        if report and ok:
            preview = text[:40] or "（无文字）"
            report("ocr", i / total, f"OCR {i}/{total} · {name} · {preview}")
    return out, used_engine


def evidence_for_frames(pub, frames, *, enabled, engine="auto", lang="", report=None) -> dict:
    """Recognize each image digest once and keep the backend's raw lines."""
    import platform
    import sys

    from .evidence import OCR_FIELDS, canonical, digest, file_digest, stage_record
    from .preprocess import load_stage, store_stage, version_of

    def backend_config(name):
        if name == "windows":
            # Resolve the profile language before caching an automatic language selection.
            actual = lang
            try:
                cmd = [str(_WIN_PS), "-NoProfile", "-Command",
                       "$null=[Windows.Media.Ocr.OcrEngine,Windows.Foundation,ContentType=WindowsRuntime];"
                       "[Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages().RecognizerLanguage.LanguageTag"]
                if not actual:
                    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10,
                                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    actual = proc.stdout.strip() if proc.returncode == 0 else ""
            except (OSError, subprocess.SubprocessError):
                pass
            version = f"{platform.version()}:{file_digest(_SCRIPT)}" if sys.platform == "win32" else None
            return version, actual or None
        if name == "rapidocr":
            return version_of("rapidocr-onnxruntime"), None
        if name == "tesseract":
            import shutil

            executable = shutil.which("tesseract")
            language = lang or "chi_sim+eng"
            try:
                proc = subprocess.run([executable, "--list-langs"], capture_output=True, text=True,
                                      timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                match = re.search(r' in "([^"]+)"', proc.stdout)
                if match and proc.returncode == 0:
                    from .evidence import hash_record

                    data = [file_digest(Path(match[1]) / f"{code}.traineddata") for code in language.split("+")]
                    return hash_record("tesseract", file_digest(Path(executable)), data), language
            except (OSError, subprocess.SubprocessError, TypeError):
                pass
            return None, language
        return None, lang or None

    def result(status, backend=None, lines=None, error=None):
        return dict(zip(OCR_FIELDS, (status, backend, lines,
                                     "\n".join(line["text"] for line in lines) if lines is not None else None,
                                     error)))

    if not frames:
        return {}
    available = available_engines() if enabled else []
    backends = available if engine == "auto" else [name for name in available if name == engine]
    configs = {name: backend_config(name) for name in backends}
    published_stages = {s["fingerprint"]: s for s in pub.previous.get("processing", [])
                        if s["stage"] == "ocr" and s["status"] == "ok"}
    published_frames = {f["sha256"]: f for f in pub.previous.get("frames", [])}
    out = {}
    by_digest = {}
    for i, path in enumerate(frames, 1):
        from .evidence import check_cancelled

        check_cancelled(pub.cancelled)
        sha = file_digest(path)
        if sha in by_digest:
            out[path.name] = by_digest[sha]
            continue
        stage = stage_record("ocr", sha, "videotb", "1", {"enabled": enabled}, [sha],
                             status="unavailable" if enabled else "disabled")
        ocr = result("unavailable", error="backend_missing") if enabled else result("disabled")
        for name, (version, language) in configs.items():
            params = dict(engine=name, language=language, options={})
            stage = stage_record("ocr", sha, name, version, params, [sha], requested={"engine": engine})
            cacheable = name != "windows" or language is not None
            hit = load_stage(pub, stage, reusable=cacheable)
            if hit:
                saved, ocr, _ = hit
                stage = {**stage, "output_sha256": saved["output_sha256"]}
                break
            saved = published_stages.get(stage["fingerprint"])
            if version and cacheable and saved and sha in published_frames:
                raw = {key: published_frames[sha][key] for key in OCR_FIELDS}
                if digest(canonical(raw)) == saved["output_sha256"]:
                    ocr = raw
                    stage = {**stage, "output_sha256": saved["output_sha256"]}
                    break
            observed = ocr_image(path, engine=name, lang=language or "")
            backend = {"name": name, "version": version, "language": observed.get("language")}
            if observed["ok"]:
                lines = observed.get("raw_lines")
                if lines is None:
                    lines = [{"text": line} for line in observed["lines"]]
                ocr = result("ok", backend, lines) if any(line["text"].strip() for line in lines) else (
                    result("empty", backend, []))
                # If the backend chose a different language, record it and decline reuse under the request.
                if backend["language"] != language:
                    params = {**params, "language": backend["language"]}
                    stage = stage_record("ocr", sha, name, version, params, [sha], requested={"engine": engine})
                    cacheable = False
                stage = store_stage(pub, stage, ocr, reusable=cacheable)
                break
            ocr = result("failed", backend, error="recognition_failed")
            stage = {**stage, "status": "failed"}
        if enabled and ocr["ocr_status"] not in ("ok", "empty"):
            old = read_cache(path.parent, path.name)
            if old is not None:
                ocr = {**result("legacy_partial"), "legacy_ocr_excerpt": old}
        pub.stages.append(stage)
        out[path.name] = by_digest[sha] = ocr
        if report:
            report("ocr", i / len(frames), f"OCR {i}/{len(frames)} · {path.name} · {ocr['ocr_status']}")
    return out


def display_ocr(raw: dict, limit: int) -> str:
    if raw["ocr_status"] == "legacy_partial":
        return raw.get("legacy_ocr_excerpt", "")[:limit]
    return " ".join(text for line in raw.get("ocr_lines") or [] if (text := normalize(line["text"])))[:limit]
