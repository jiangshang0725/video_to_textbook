# -*- coding: utf-8 -*-
"""粗稿生成：把 srt 字幕与截图按时间轴对齐，产出可直接喂给大模型改写的素材。

两种切法（对应旧版 rough.md / rough_slides.md）：
- window：按固定时间窗切，适合口语讲解型视频；
- slide ：一张截图 = 一页幻灯片，适合课件型视频（一页一节）。

另外把旧版硬编码的改写提示词抽成常量，并支持传入来源链接。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import PipelineError, ReportFn
from .frames import frame_seconds, hhmmss

_TIME_LINE_RE = re.compile(
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[,.](\d{2,3})\s*-->\s*"
    r"(?:(\d{1,2}):)?(\d{1,2}):(\d{2})[,.](\d{2,3})"
)
_RAW_TIME_LINE_RE = re.compile(
    r"(?:(\d+):)?(\d{2}):(\d{2})[,.](\d+)[ \t]+-->[ \t]+"
    r"(?:(\d+):)?(\d{2}):(\d{2})[,.](\d+)(?:[ \t]+[^\r\n]+)?"
)

PROMPT_WINDOW = """下面是一段技术视频的机器转写逐字稿，已按 {window} 秒窗口切分，并在每个窗口后附上该时段的视频截图引用。请把它改写成一篇中文图文教程。

要求：
1. 不要逐句翻译，按知识结构重组：一句话结论 → 问题背景 → 核心方法 → 操作步骤 → 注意事项 → 适用边界。
2. 保留所有时间戳线索（如 00:03:15），方便读者回看原视频。
3. 截图引用（![](...)）请移动到与之语义最相关的位置，并在图下写一句说明；明显无关的截图可以舍弃。
4. 逐字稿是机器识别的，专有名词可能错（人名、缩写、模型名），请按上下文推断正确写法；无法确定的保留原文并标注「疑似」。
5. 不要编造视频里没有的实验数据、结论或引用；视频没讲清楚的就说「视频未展开」。
6. 输出 Markdown，标题层级清晰，代码/命令用代码块，术语首次出现给英文原文。"""

PROMPT_SLIDE = """下面是一份按幻灯片逐页整理的素材：每一节给一张截图（可能内嵌字幕与图表），以及这一页停留期间讲的话（机器转写）。请据此写一篇中文图文教程。

要求：
1. 以页为单位重组，但不要逐页复述——先归并成若干章，每章 3~8 页。
2. 每章结构：一句话结论 → 为什么 → 怎么做 → 图和公式在说什么 → 局限。
3. 公式、实验规模、结论原话以截图里的文字为准，不要照机器转写猜。
4. 图片引用保留在对应位置，图下加一句说明。
5. 不要编造视频没讲的实验或引用；没展开的写「视频未展开」。
6. 输出 Markdown，术语首次出现给英文原文。"""


# ------------------------------------------------------------------ SRT


def _seconds(hours: str | None, minutes: str, seconds: str, fraction: str) -> float:
    frac = fraction[:3] if len(fraction) >= 3 else fraction + "0" * (3 - len(fraction))
    return (int(hours or 0) * 3600 + int(minutes) * 60 + int(seconds)
            + int(frac or 0) / 1000)


def _parse_json_transcript(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="ignore"))
    except (OSError, json.JSONDecodeError):
        return []
    segments = data.get("segments") if isinstance(data, dict) else data
    if not isinstance(segments, list):
        return []
    items: list[dict] = []
    for segment in segments:
        if not isinstance(segment, dict) or segment.get("text") is None:
            continue
        try:
            start, end = float(segment.get("start", 0)), float(segment.get("end", 0))
        except (TypeError, ValueError):
            continue
        text = str(segment.get("text") or "").strip()
        if text:
            items.append({"start": start, "end": max(start, end), "text": text})
    return items


def parse_srt(path: Path) -> list[dict]:
    """解析 SRT / WebVTT / Whisper JSON，统一返回 [{start, end, text}] 秒。"""
    path = Path(path)
    if path.suffix.lower() == ".json":
        return _parse_json_transcript(path)
    raw = path.read_text(encoding="utf-8", errors="ignore").lstrip("\ufeff").strip()
    if raw.upper().startswith("WEBVTT"):
        raw = raw.split("\n", 1)[1] if "\n" in raw else ""
    items: list[dict] = []
    for block in re.split(r"\r?\n\r?\n+", raw):
        lines = [ln for ln in block.splitlines() if ln.strip()]
        if len(lines) < 2:
            continue
        time_line = next((ln for ln in lines if "-->" in ln), None)
        if not time_line:
            continue
        match = _TIME_LINE_RE.search(time_line)
        if not match:
            continue
        h, m, s, ms, h2, m2, s2, ms2 = match.groups()
        start = _seconds(h, m, s, ms)
        end = _seconds(h2, m2, s2, ms2)
        text = " ".join(lines[lines.index(time_line) + 1:]).strip()
        if text:
            items.append({"start": start, "end": max(start, end), "text": text})
    return items


def read_raw_cues(path: Path, *, whisper: bool = False) -> list[dict]:
    """Read source-order cues without applying the compatibility text cleanup."""
    from .evidence import read_json, milliseconds

    def cue(start, end, precision, text, confidence=None):
        # 外部字幕/Whisper 末段常见零长、倒序或略越界；不要因为一条坏 cue
        # 让整份素材无法生成。保留原文，夹到至少 1ms 的正区间。
        if not isinstance(text, str):
            text = "" if text is None else str(text)
        start = max(0, int(start))
        end = max(start + 1, int(end))
        return dict(start_ms=start, end_ms=end, precision_ms=precision, asr_raw=text,
                    suspected_noise=is_suspicious(text), confidence=confidence)

    def timestamp(h, m, s, fraction):
        if int(s) >= 60 or (h and int(m) >= 60):
            raise ValueError("invalid clock components")
        seconds = int(h or 0) * 3600 + int(m) * 60 + int(s)
        return seconds * 1000 + milliseconds("0." + fraction)

    location = 0
    try:
        if path.suffix.lower() == ".json":
            values = read_json(path, bom=True)["segments"]
            if not isinstance(values, list):
                raise ValueError("segments must be an array")
            out = []
            from decimal import Decimal
            for ordinal, row in enumerate(values, 1):
                location = ordinal
                start, end = row["start"], row["end"]
                if type(start) not in (int, Decimal) or type(end) not in (int, Decimal):
                    raise ValueError("expected numeric start and end")
                precision = 20 if whisper else max(
                    1, *(10 ** max(0, 3 + Decimal(n).as_tuple().exponent) for n in (start, end))
                )
                confidence = {key: row[key] for key in
                              ("avg_logprob", "no_speech_prob", "compression_ratio")
                              if row.get(key) is not None}
                out.append(cue(milliseconds(start), milliseconds(end), precision,
                               row["text"], confidence or None))
            return out

        raw = path.read_bytes().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        blocks = re.split(r"\n{2,}", raw.strip("\n"))
        vtt = path.suffix.lower() == ".vtt"
        if vtt:
            if not blocks or not re.fullmatch(r"WEBVTT(?:[ \t].*)?", blocks[0].split("\n")[0]):
                raise ValueError("missing WEBVTT header")
            if "-->" in blocks[0]:
                raise ValueError("missing separator after WEBVTT header")
            blocks = blocks[1:]
        out = []
        for ordinal, block in enumerate(blocks, 1):
            location = ordinal
            if not block:
                continue
            lines = block.split("\n")
            if vtt and (lines[0] in ("NOTE", "STYLE", "REGION") or lines[0].startswith(("NOTE ", "NOTE\t"))):
                continue
            if not vtt and "-->" not in lines[0] and not lines[0].strip().isdigit():
                continue
            time_index = 0 if "-->" in lines[0] else 1
            if time_index >= len(lines):
                continue
            match = _RAW_TIME_LINE_RE.fullmatch(lines[time_index].strip())
            if match is None:
                continue
            start, end = match.groups()[:4], match.groups()[4:]
            precision = 10 ** max(0, 3 - min(len(start[3]), len(end[3])))
            out.append(cue(timestamp(*start), timestamp(*end), precision,
                           "\n".join(lines[time_index + 1:])))
        return out
    except (AttributeError, KeyError, IndexError, TypeError, ValueError) as exc:
        raise PipelineError(f"字幕 {path.name} 记录 {location} 无法读取：{exc}") from exc


def is_suspicious(text: str) -> bool:
    """识别 Whisper 在静音/BGM 段落的幻觉：纯符号串，或 1~2 个字符的碎片。

    正常短句（"low"、"so I"）必须保留，所以只判这两类。
    """
    core = [c for c in text if not c.isspace()]
    if not core:
        return True
    if sum(c.isalpha() or c.isdigit() for c in core) == 0:
        return True
    return len(core) <= 2


# ------------------------------------------------------------------ 渲染


def _meta_lines(stem: str, *, total: float, frames_count: int, clean: int, noise: int,
                video_url: str) -> list[str]:
    out = ["## 0. 素材元信息", ""]
    if video_url:
        out.append(f"- 来源视频：{video_url}")
    out += [
        f"- 视频标题：{stem}",
        f"- 时长：约 {hhmmss(total)}（{int(total)} 秒）",
        f"- 抽帧：{frames_count} 张，存放在 `frames/`，文件名内含秒级时间戳",
        "- 字幕：Whisper 机器转写，**未经人工校对**，专有名词可能存在识别错误，改写时结合上下文判断",
        "- 有效语音：%d 段；疑似静音/BGM 幻觉：%d 段（已剔除，见文末）" % (clean, noise),
        "",
        "---",
        "",
    ]
    return out


def build_window_doc(
    stem: str,
    segments: list[dict],
    frames: list[dict],
    *,
    window_sec: int = 120,
    video_url: str = "",
) -> str:
    total = max((s["end"] for s in segments), default=0)
    clean = [s for s in segments if not is_suspicious(s["text"])]
    noise = [s for s in segments if is_suspicious(s["text"])]
    bucket = max(10, int(window_sec))
    lines = [f"# {stem}", ""]
    lines += _meta_lines(stem, total=total, frames_count=len(frames), clean=len(clean),
                         noise=len(noise), video_url=video_url)

    for wi in range(int(total // bucket) + 1):
        lo, hi = wi * bucket, (wi + 1) * bucket
        seg_in = [s for s in clean if lo <= s["start"] < hi]
        frame_in = [f for f in frames if lo <= f["sec"] < hi]
        if not seg_in and not frame_in:
            continue
        lines.append(f"## {hhmmss(lo)} – {hhmmss(min(hi, int(total)))}")
        lines.append("")
        if seg_in:
            lines.append("**讲解逐字稿**")
            lines.append("")
            lines += [f"- `{hhmmss(s['start'])}` {s['text']}" for s in seg_in]
            lines.append("")
        if frame_in:
            lines.append("**本段截图**")
            lines.append("")
            for fr in frame_in:
                lines.append(f"![{hhmmss(fr['sec'])} 画面](frames/{fr['name']})")
                lines.append("")
                lines.append(f"> 截图时间 {hhmmss(fr['sec'])}")
                lines.append("")
    lines += ["---", "", "## 附录 A：全部截图索引", ""]
    lines += [f"- {hhmmss(f['sec'])} → `frames/{f['name']}`" for f in frames]
    lines.append("")
    if noise:
        lines += ["## 附录 B：疑似 ASR 幻觉片段（建议忽略）", "",
                  "以下片段多为静音或背景音乐段落，Whisper 产生了无意义输出：", ""]
        lines += [f"- `{hhmmss(s['start'])}` {s['text'][:80]}" for s in noise[:30]]
        lines.append("")
    lines += ["---", "", "## 附录 C：建议的改写提示词", "", "```text",
              PROMPT_WINDOW.format(window=bucket), "```", ""]
    return "\n".join(lines)


def build_slide_doc(
    stem: str,
    segments: list[dict],
    frames: list[dict],
    *,
    video_url: str = "",
) -> str:
    total = max((s["end"] for s in segments), default=0)
    clean = [s for s in segments if not is_suspicious(s["text"])]
    noise = [s for s in segments if is_suspicious(s["text"])]

    lines = [f"# {stem}", "", "## 说明", ""]
    if video_url:
        lines.append(f"- 来源视频：{video_url}")
    lines += [
        f"- 时长：约 {hhmmss(total)}，共 {len(frames)} 页（每页配一张截图）",
        "- 字幕是机器转写、未经校对；画面内嵌文字与转写冲突时，以画面为准",
        "- 每节 = 一页截图 + 这一页停留期间讲的话，可一页一节地写成教程",
        "",
        "---",
        "",
    ]

    for idx, fr in enumerate(frames):
        start = fr["sec"]
        end = frames[idx + 1]["sec"] if idx + 1 < len(frames) else total + 1
        spoken = [s for s in clean if start <= s["start"] < end]
        lines += [f"## 图 {idx + 1:02d} · {hhmmss(start)}", "",
                  f"![{hhmmss(start)} 画面](frames/{fr['name']})", ""]
        if spoken:
            lines += ["这一页讲的话：", ""]
            lines += [f"- `{hhmmss(s['start'])}` {s['text']}" for s in spoken]
            lines.append("")
        else:
            lines += ["> 这一段没有有效语音（画面停留或静音）。", ""]
        lines += ["<!-- 上面这张图就是这一页幻灯片的正文，改写时以图内文字为准 -->", ""]

    tail = [s for s in clean if s["start"] >= total]
    if tail:
        lines += [f"## 结尾补充 · {hhmmss(total)}", ""]
        lines += [f"- `{hhmmss(s['start'])}` {s['text']}" for s in tail]
        lines.append("")
    if noise:
        lines += ["---", "", "## 附录：疑似 ASR 幻觉片段（忽略即可）", ""]
        lines += [f"- `{hhmmss(s['start'])}` {s['text'][:80]}" for s in noise[:30]]
        lines.append("")
    lines += ["---", "", "## 附录：建议的改写提示词", "", "```text", PROMPT_SLIDE, "```", ""]
    return "\n".join(lines)


def build_rough(
    out_dir: Path,
    srt_path: Path,
    *,
    window_sec: int = 120,
    video_url: str = "",
    report: ReportFn | None = None,
) -> dict:
    """生成 rough.md 与 rough_slides.md，返回 {file: Path, frames, segments}。"""
    out_dir = Path(out_dir)
    srt_path = Path(srt_path)
    if not srt_path.exists():
        raise PipelineError(f"没找到字幕：{srt_path}")

    segments = parse_srt(srt_path)
    if report:
        report("rough", 0.2, f"解析字幕 {len(segments)} 段")

    frames_dir = out_dir / "frames"
    frames = sorted(
        ({"sec": frame_seconds(p.name), "name": p.name}
         for p in frames_dir.glob("*.jpg") if frame_seconds(p.name) >= 0),
        key=lambda f: f["sec"],
    )
    if report:
        report("rough", 0.5, f"对齐 {len(frames)} 张截图")

    stem = srt_path.stem
    rough_path = out_dir / "rough.md"
    rough_path.write_text(
        build_window_doc(stem, segments, frames, window_sec=window_sec, video_url=video_url),
        encoding="utf-8",
    )
    slides_path = out_dir / "rough_slides.md"
    slides_path.write_text(build_slide_doc(stem, segments, frames, video_url=video_url), encoding="utf-8")

    if report:
        report("rough", 1.0, f"粗稿完成：{rough_path.name} / {slides_path.name}")
    return {
        "rough": rough_path,
        "slides": slides_path,
        "frames": len(frames),
        "segments": len(segments),
    }
