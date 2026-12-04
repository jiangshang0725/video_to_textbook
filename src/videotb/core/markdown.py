# -*- coding: utf-8 -*-
"""教材初稿 materials.md。

旧版的问题：字幕按字数切段、图片按顺序平铺，图文完全不对应。
现在：如果目录里有 srt，就按时间把「这一段讲的话」和「这一段的截图」放进同一节；
没有 srt 时退回旧的字数切分 + 顺序插图。
"""

from __future__ import annotations

from pathlib import Path

from . import ReportFn
from .frames import hhmmss
from .rough import is_suspicious, parse_srt


def _split_by_chars(text: str, max_chars: int = 1200) -> list[str]:
    paragraphs = [p.strip() for p in text.splitlines() if p.strip()]
    sections: list[str] = []
    current = ""
    for p in paragraphs:
        if len(current) + len(p) > max_chars:
            if current.strip():
                sections.append(current.strip())
            current = p
        else:
            current += "\n\n" + p
    if current.strip():
        sections.append(current.strip())
    return sections or ["未识别到有效字幕文本。"]


def generate_materials(
    *,
    video_path: Path,
    transcript_path: Path,
    frames: list | None,
    out_md: Path,
    title: str,
    srt_path: Path | None = None,
    window_sec: int = 90,
    video_url: str = "",
    report: ReportFn | None = None,
) -> Path:
    """生成图文教材 Markdown 初稿。frames 为 core.frames.FrameInfo 列表。"""
    out_md = Path(out_md)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    frames = frames or []
    rel = lambda p: Path(p).relative_to(out_md.parent).as_posix()  # noqa: E731

    lines: list[str] = [f"# {title}", ""]

    # ── 课程信息 ───────────────────────────────────────────
    lines += ["## 一、课程信息", ""]
    if video_url:
        lines.append(f"- 来源视频：{video_url}")
    lines += [
        f"- 视频文件：`{Path(video_path).name}`",
        f"- 字幕文件：`{Path(transcript_path).name}`",
        f"- 抽取图片数量：{len(frames)}",
        "",
        "## 二、学习目标",
        "",
        "> 这一节建议交给大模型根据全文生成，或手工补 3~5 条。",
        "",
        "- 理解本节课的核心概念",
        "- 掌握关键代码或操作流程",
        "- 能够根据教材复现视频中的案例",
        "",
        "## 三、图文教材初稿",
        "",
    ]

    segments = []
    if srt_path and Path(srt_path).exists():
        try:
            segments = [s for s in parse_srt(Path(srt_path)) if not is_suspicious(s["text"])]
        except OSError:
            segments = []

    if report:
        report("markdown", 0.2, f"素材：字幕 {len(segments)} 段 / 截图 {len(frames)} 张")

    if segments:
        # ── 按时间窗对齐：图文同节 ──────────────────────────
        total = max(s["end"] for s in segments)
        bucket = max(30, int(window_sec))
        section_no = 0
        for wi in range(int(total // bucket) + 1):
            lo, hi = wi * bucket, (wi + 1) * bucket
            seg_in = [s for s in segments if lo <= s["start"] < hi]
            frame_in = [f for f in frames if lo <= f.time_sec < hi]
            if not seg_in and not frame_in:
                continue
            section_no += 1
            lines += [f"### {section_no}. {hhmmss(lo)} – {hhmmss(min(hi, int(total)))}", ""]
            for s in seg_in:
                lines += [f"`{hhmmss(s['start'])}` {s['text']}", ""]
            for f in frame_in:
                lines += [
                    f"![图 {f.index:02d} · {hhmmss(f.time_sec)}]({rel(f.path)})",
                    "",
                    f"> 截图时间 {hhmmss(f.time_sec)}，触发原因：{f.reason}",
                    "",
                ]
        if report:
            report("markdown", 0.7, f"已按 {bucket}s 时间窗生成 {section_no} 节")
    else:
        # ── 无时间轴：字数切分 + 顺序插图（旧行为）──────────
        text = Path(transcript_path).read_text(encoding="utf-8", errors="ignore")
        sections = _split_by_chars(text)
        frame_idx = 0
        for i, section in enumerate(sections, start=1):
            lines += [f"### {i}. 内容片段 {i}", "", section, ""]
            if frame_idx < len(frames):
                f = frames[frame_idx]
                lines += [
                    f"![图{i}：视频时间 {hhmmss(f.time_sec)}]({rel(f.path)})",
                    "",
                    f"> 图{i} 来源时间：{hhmmss(f.time_sec)}，抽取原因：{f.reason}",
                    "",
                ]
                frame_idx += 1

    # ── 附录：全部截图 ─────────────────────────────────────
    if frames:
        lines += ["## 四、全部关键截图索引", ""]
        for f in frames:
            lines += [
                f"- 图 {f.index:04d}：{hhmmss(f.time_sec)}，原因：{f.reason}",
                f"  ![]({rel(f.path)})",
                "",
            ]

    lines += ["## 五、下一步", "",
              "1. 把 `rough.md`（按时间窗）或 `rough_slides.md`（按幻灯片）连同本文件一起交给大模型改写；",
              "2. 改写稿存成 `tutorial.md`，再按需导出 LaTeX / Notebook。", ""]

    out_md.write_text("\n".join(lines), encoding="utf-8")
    if report:
        report("markdown", 1.0, f"教材初稿：{out_md.name}")
    return out_md
