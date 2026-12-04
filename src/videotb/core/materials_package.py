# -*- coding: utf-8 -*-
"""素材包：把工作区整理成 ``ai_input_package/``。

结构对齐参考项目 ``video_textbook_agent``：
    ai_input_package/
        materials.md          给模型看的素材正文（课程信息 + 任务说明 + 分页素材 + 截图）
        materials_index.json  给程序用的结构化索引（每页的讲解、主图、画面文字）
        route_result.json     路由结果（由 router 写入）

**按页切分（不是按时间窗）**：视频里一页幻灯片往往停留十几秒到几分钟，按固定时间窗切会把
同一页拆到两段、把两页塞进一段，模型看到的就变成「一大段音频 + 几个图名」。
这里先用感知哈希把截图归成「页」，每页给：主图（OCR 文字最多的那一张）、画面文字、这一页讲的话。
这样模型天生按页写，图和文一一对应，不会退化成只有音频。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

from . import PipelineError, ReportFn
from .frames import frame_seconds, hhmmss
from .ocr import ocr_frames
from .rough import is_suspicious, parse_srt
from .vision import dhash, hamming
from .workspace import Workspace

PACKAGE_DIR = "ai_input_package"
MATERIALS_MD = "materials.md"
MATERIALS_INDEX = "materials_index.json"
ROUTE_RESULT = "route_result.json"

# 同一页幻灯片的判定
PAGE_HASH_THRESHOLD = 6      # 没有文字时，用画面哈希兜底
TEXT_SIM_THRESHOLD = 0.72    # 有文字时，用画面文字的相似度判断是不是同一页
MIN_PAGE_SEC = 6.0


def package_dir(ws: Workspace) -> Path:
    return ws.root / PACKAGE_DIR


# ---------------------------------------------------------------- 分页


def _text_key(text: str) -> str:
    """归一化画面文字：去掉空白与标点，只留下内容，方便比较。"""
    return re.sub(r"[\s\u3000·．.,，、。:：;；!！?？\-—_()（）\[\]【】\"'“”‘’|/\\]+", "", text or "")


def _similar(a: str, b: str) -> bool:
    """两帧画面文字是否在讲同一页：用字符二元组的 Jaccard 相似度。"""
    ka, kb = _text_key(a), _text_key(b)
    if not ka and not kb:
        return True                     # 都没有文字，交给哈希判断
    if not ka or not kb:
        return False                    # 一个有一没有，算换页
    if abs(len(ka) - len(kb)) > max(len(ka), len(kb)) * 0.75:
        return False
    grams_a = {ka[i:i + 2] for i in range(len(ka) - 1)} or {ka}
    grams_b = {kb[i:i + 2] for i in range(len(kb) - 1)} or {kb}
    return len(grams_a & grams_b) / len(grams_a | grams_b) >= TEXT_SIM_THRESHOLD


def group_into_pages(frames: list[dict], ocr_map: dict[str, str], *,
                     threshold: int = PAGE_HASH_THRESHOLD,
                     min_page_sec: float = MIN_PAGE_SEC) -> list[list[dict]]:
    """把截图归成「页」。

    主信号是**画面文字**：同一页幻灯片停留期间，画面上印着的字基本不变；
    而人一动，感知哈希就变（实测相邻帧哈希距离中位数 19），所以哈希只能兜底。
    """
    if not frames:
        return []

    digests = [dhash(f["path"]) for f in frames]
    groups: list[list[int]] = [[0]]
    for i in range(1, len(frames)):
        head = groups[-1][0]
        text_a = ocr_map.get(frames[head]["name"], "")
        text_b = ocr_map.get(frames[i]["name"], "")
        if _text_key(text_a) or _text_key(text_b):
            same = _similar(text_a, text_b)
        else:
            same = hamming(digests[head], digests[i]) <= threshold
        if same:
            groups[-1].append(i)
        else:
            groups.append([i])

    # 说明：抽帧是「几秒到几十秒一张」，一帧就代表一段画面，
    # 所以这里不再把「单帧的页」并到前一页——那样会把整段视频压成 1~2 页，
    # 讲义就又退化成只有音频。页数过多交给 build_package 里的 max_segments 合并。
    return [[frames[i] for i in group] for group in groups]


def _pick_representative(group: list[dict], ocr_map: dict[str, str]) -> dict:
    """一页里选一张主图：优先 OCR 文字最多（信息量最大），其次取这一页最后一张。"""

    def score(frame: dict) -> tuple[int, float]:
        text = (ocr_map.get(frame["name"]) or "").strip()
        return (len(text), frame["sec"])

    return max(group, key=score)


def _split_by_time(frames: list[dict], segments_raw: list[dict], total: float,
                   chunk: int) -> list[dict]:
    """兜底：画面几乎不变（口播、人像）时按固定时间窗切。

    每个时间窗都要配一张图：窗内没有截图就取时间上最近的一张，
    否则这些段落会没有配图，讲义又会变成纯文字。
    """
    chunk = max(20, int(chunk or 180))
    pages: list[dict] = []
    lo = 0.0
    while lo < total:
        hi = min(lo + chunk, total + 0.001)
        text_in = [s for s in segments_raw if lo <= s["start"] < hi]
        frames_in = [f for f in frames if lo <= f["sec"] < hi]
        if not frames_in and frames:
            mid = (lo + hi) / 2
            frames_in = [min(frames, key=lambda f: abs(f["sec"] - mid))]
        if text_in or frames_in:
            pages.append({"start": lo, "end": min(hi, total),
                          "frames": frames_in, "text_in": text_in})
        lo = hi
    return pages


# ---------------------------------------------------------------- 主流程


def build_package(
    ws: Workspace,
    *,
    title: str = "",
    video: str = "",
    video_url: str = "",
    duration: float = 0.0,
    chunk_sec: int = 180,
    max_segments: int = 30,
    max_chars_per_segment: int = 1500,
    frames_per_segment: int = 4,
    media_mode: str = "ocr",
    ocr_engine: str = "auto",
    ocr_max_chars: int = 600,
    frame_dedupe: bool = True,
    srt_path: Path | None = None,
    report: ReportFn | None = None,
    cancelled=None,
) -> dict:
    """生成素材包，返回 {dir, materials_md, index_path, index}。"""
    srt = srt_path or next(iter(ws.srt_files()), None)
    if srt is None:
        raise PipelineError("工作区里没有 .srt 字幕，无法生成素材包（先跑一次转写）")

    def say(frac: float, msg: str) -> None:
        if report:
            report("report", max(0.0, min(1.0, frac)), msg)

    frames = [
        {"index": i, "sec": float(frame_seconds(p.name)), "name": p.name, "path": p,
         "reason": _reason_from_name(p.name)}
        for i, p in enumerate(ws.frame_files(), start=1)
    ]
    segments_raw = [s for s in parse_srt(srt) if not is_suspicious(s["text"])]
    if not segments_raw:
        raise PipelineError("字幕全都是噪声（静音/BGM 幻觉），无法分段")
    total = max(s["end"] for s in segments_raw)

    # ── 1. 画面文字（先做：分页要靠它判断「这一页有没有换」）──────
    ocr_map: dict[str, str] = {}
    engine_used = ""
    if media_mode in ("ocr", "vision") and frames:
        say(0.05, f"读取 {len(frames)} 张截图的画面文字…")
        ocr_map, engine_used = ocr_frames(
            [{"name": f["name"], "sec": f["sec"]} for f in frames],
            ws.frames_dir, engine=ocr_engine, max_chars=ocr_max_chars,
            report=lambda _s, frac, msg: say(0.05 + 0.18 * frac, msg),
            cancelled=cancelled,
        )
        filled = sum(1 for v in ocr_map.values() if v.strip())
        say(0.23, f"画面文字：{filled}/{len(ocr_map)} 张有字（{engine_used or '缓存'}）")

    # ── 2. 分页 ────────────────────────────────────────────
    page_groups = group_into_pages(frames, ocr_map)
    segmentation = "page"
    if len(page_groups) < 2:
        # 只有一页（画面文字自始至终没变）才退回时间窗；页数过多靠 max_segments 合并，
        # 不要因为“页太多”就丢掉分页——那会把讲义又退化成只有音频。
        page_groups = []
        segmentation = "time"
    say(0.26, f"分页：{len(page_groups) if page_groups else '—'} 页（{segmentation}）")

    # ── 3. 组装段落 ────────────────────────────────────────
    segments: list[dict] = []
    if page_groups:
        for i, group in enumerate(page_groups):
            start = group[0]["sec"]
            end = page_groups[i + 1][0]["sec"] if i + 1 < len(page_groups) else total
            text_in = [s for s in segments_raw if start <= s["start"] < max(end, start + 0.5)]
            rep = _pick_representative(group, ocr_map)
            segments.append(_make_segment(len(segments) + 1, start, end, text_in, group, rep,
                                          ocr_map, keep_frames=frames_per_segment))
    else:
        for page in _split_by_time(frames, segments_raw, total, chunk_sec):
            group = page["frames"]
            rep = _pick_representative(group, ocr_map) if group else None
            segments.append(_make_segment(len(segments) + 1, page["start"], page["end"],
                                          page["text_in"], group, rep, ocr_map,
                                          keep_frames=frames_per_segment))

    # 页数太多就合并相邻页（保留每页的主图）
    if len(segments) > max_segments:
        segments = _merge_segments(segments, max_segments)
    if not segments:
        raise PipelineError("分段结果为空")

    index = {
        "title": title or ws.manifest().get("title") or _stem_title(srt, ws),
        "video_path": video or ws.manifest().get("video", ""),
        "video_url": video_url or ws.manifest().get("video_url", ""),
        "transcript_path": str(srt),
        "workspace": ws.root.name,
        "duration_sec": round(total, 1),
        "duration_text": hhmmss(duration or total),
        "frame_count": len(frames),
        "segment_count": len(segments),
        "segmentation": segmentation,
        "media_mode": media_mode,
        "ocr_engine": "" if engine_used == "cache" else engine_used,
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "sample_frames": [
            {"index": f["index"], "time_sec": round(f["sec"], 1), "time_text": hhmmss(f["sec"]),
             "path": str(f["path"]), "reason": f["reason"]}
            for f in frames[:: max(1, len(frames) // 8)][:8]
        ],
        "segments": segments,
    }

    out_dir = package_dir(ws)
    out_dir.mkdir(parents=True, exist_ok=True)
    md_path = out_dir / MATERIALS_MD
    index_path = out_dir / MATERIALS_INDEX
    md_path.write_text(_render_materials_md(index, ws), encoding="utf-8")
    index_path.write_text(json.dumps(index, ensure_ascii=False, indent=2), encoding="utf-8")

    with_image = sum(1 for s in segments if s.get("image"))
    say(0.30, f"素材包完成：{len(segments)} 段 / {with_image} 段带主图 → {PACKAGE_DIR}/")
    return {"dir": out_dir, "materials_md": md_path, "index_path": index_path, "index": index}


def _make_segment(seg_id: int, start: float, end: float, text_in: list[dict],
                  group: list[dict], rep: dict | None, ocr_map: dict[str, str],
                  *, keep_frames: int = 4) -> dict:
    chosen = group[:keep_frames] if len(group) > keep_frames else group
    if rep is not None and all(f["name"] != rep["name"] for f in chosen):
        chosen = [rep, *chosen[: max(0, keep_frames - 1)]]
    screen_text = (ocr_map.get(rep["name"], "") if rep else "").strip()
    title_hint = ""
    if screen_text:
        first = re.split(r"[。！？\n]", screen_text.strip())[0].strip()
        title_hint = first[:40]
    return {
        "segment_id": seg_id,
        "start": round(start, 2),
        "end": round(end, 2),
        "start_text": hhmmss(start),
        "end_text": hhmmss(end),
        "image": rep["name"] if rep else "",
        "image_time": hhmmss(rep["sec"]) if rep else hhmmss(start),
        "title_hint": title_hint,
        "screen_text": screen_text[:1200],
        "text": "\n\n".join(s["text"] for s in text_in).strip(),
        "frames": [
            {"index": f["index"], "time_sec": round(f["sec"], 1), "time_text": hhmmss(f["sec"]),
             "path": str(f["path"]), "name": f["name"], "reason": f["reason"],
             "screen_text": (ocr_map.get(f["name"], "") or "")[:600]}
            for f in chosen
        ],
    }


def _merge_segments(segments: list[dict], limit: int) -> list[dict]:
    """段太多时把相邻两段合并（保留两段的主图），直到不超过 limit。"""
    items = list(segments)
    limit = max(1, int(limit or 1))          # 0/None 当 1 处理，别让 min(range(0)) 炸掉
    while len(items) > limit and len(items) > 1:
        # 每次合并「文字最少」的相邻对
        best = min(range(len(items) - 1),
                   key=lambda i: len(items[i]["text"]) + len(items[i + 1]["text"]))
        left, right = items[best], items[best + 1]
        frames = left["frames"] + [f for f in right["frames"] if f["name"] != left.get("image")]
        merged = {
            **left,
            "end": right["end"],
            "end_text": right["end_text"],
            "text": (left["text"] + "\n\n" + right["text"]).strip(),
            "screen_text": (left.get("screen_text", "") + " " + right.get("screen_text", "")).strip()[:1200],
            "frames": frames,
        }
        items[best:best + 2] = [merged]
    for i, seg in enumerate(items, start=1):
        seg["segment_id"] = i
    return items


# ---------------------------------------------------------------- 渲染


def _reason_from_name(name: str) -> str:
    return "scene" if "scene" in name else "fixed"


def _stem_title(srt: Path, ws: Workspace) -> str:
    stem = re.sub(r"^\d+-\d+\.", "", srt.stem)
    return stem or ws.root.name


def _render_materials_md(index: dict, ws: Workspace) -> str:
    lines: list[str] = [f"# {index.get('title', '')}", ""]
    lines += ["## 一、课程信息", ""]
    if index.get("video_url"):
        lines.append(f"- 来源视频：{index['video_url']}")
    lines += [
        f"- 视频文件：`{Path(index.get('video_path') or '').name or '（未记录）'}`",
        f"- 字幕文件：`{Path(index.get('transcript_path') or '').name}`",
        f"- 时长：{index.get('duration_text', '')}",
        f"- 抽取图片数量：{index.get('frame_count', 0)}",
        f"- 素材页数：{index.get('segment_count', 0)}"
        f"（切分方式：{'按画面翻页' if index.get('segmentation') == 'page' else '按时间窗'}）",
        f"- 画面文字：{'已识别（OCR ' + (index.get('ocr_engine') or '缓存') + '）' if index.get('media_mode') in ('ocr', 'vision') else '未启用'}",
        f"- 生成时间：{index.get('generated_at', '')}",
        "",
        "## 二、给 AI 大模型的任务说明",
        "",
        "请根据下面的分页素材，把这段视频整理成指定格式的教学资源文件。",
        "",
        "要求：",
        "",
        "1. 素材是按**画面翻页**切好的：每一页给了主图、画面文字（OCR 原文）和这一页讲的话。",
        "2. **每一页都要写进正文**，顺序不能乱，不能只写前几页。",
        "3. 每页正文里必须引用这一页的主图，路径就是下方给出的 `frames/...`；图注写清这页在讲什么。",
        "4. 涉及公式、数字、参数名、函数名时，以「画面文字」为准（那是画面上的原文）。",
        "5. 画面文字为空说明这页没有可识别文字（人像/纯图），不要臆测画面上写了什么。",
        "6. 不要逐字复述讲解，要整理成书面语；素材没讲到的不要补充。",
        "",
        "## 三、分页素材正文",
        "",
    ]

    for seg in index.get("segments", []):
        title = f"页 {seg['segment_id']}：{seg['start_text']} - {seg['end_text']}"
        if seg.get("title_hint"):
            title += f" ｜ {seg['title_hint']}"
        lines += [f"### {title}", ""]
        if seg.get("image"):
            caption = re.sub(r"[\[\]<>|]+", " ", str(seg.get("title_hint") or "")).strip()
            caption = re.sub(r"\s+", " ", caption)[:50] or f"{seg.get('image_time', seg['start_text'])} 画面"
            lines += [
                f"![图{seg['segment_id']}：{caption}](frames/{seg['image']})",
                "",
            ]
        if seg.get("screen_text"):
            lines += ["**画面文字（OCR 原文）**", "", f"> {seg['screen_text'][:800]}", ""]
        if seg.get("text"):
            lines += ["**这一页讲的话**", ""]
            for paragraph in str(seg["text"]).split("\n\n"):
                if paragraph.strip():
                    lines += [paragraph.strip(), ""]
        others = [f for f in (seg.get("frames") or []) if f["name"] != seg.get("image")]
        if others:
            lines += ["其他截图：" + "、".join(f"`frames/{f['name']}`" for f in others[:6]), ""]

    lines += ["## 四、全部截图索引", ""]
    for seg in index.get("segments", []):
        for f in seg.get("frames") or []:
            tag = "主图" if f["name"] == seg.get("image") else ""
            lines.append(f"- {f['time_text']} → `frames/{f['name']}`"
                         f"（页 {seg['segment_id']}{'，' + tag if tag else ''}）")
    lines.append("")
    return "\n".join(lines)

