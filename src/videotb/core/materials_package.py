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
from pathlib import Path

from . import PipelineError, ReportFn
from .frames import frame_seconds, hhmmss
from .vision import dhash, hamming
from .workspace import Workspace

PACKAGE_DIR = "ai_input_package"
MATERIALS_MD = "materials.md"
MATERIALS_INDEX = "materials_index.json"
ROUTE_RESULT = "route_result.json"

# 同一页幻灯片的判定
PAGE_HASH_THRESHOLD = 6      # 没有文字时，用画面哈希兜底
TEXT_SIM_THRESHOLD = 0.72    # 有文字时，用画面文字的相似度判断是不是同一页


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
                     threshold: int = PAGE_HASH_THRESHOLD) -> list[list[dict]]:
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


def build_package(ws: Workspace, **options) -> dict:
    """Build the evidence pack and its existing Markdown and index projections."""
    from .publication import stage_workspace

    with stage_workspace(ws, options.get("cancelled")) as pub:
        result = _build_package(pub.workspace, **options)
        if ws.publication is None:
            pub.commit()
            return pub.rebase(result)
        return result


def _build_package(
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
    ocr_lang: str = "",
    ocr_max_chars: int = 600,
    frame_dedupe: bool = True,
    srt_path: Path | None = None,
    report: ReportFn | None = None,
    cancelled=None,
) -> dict:
    from .evidence import (
        OCR_FIELDS, atomic_copy, build_pack, check_cancelled, file_digest, import_legacy, milliseconds, read_json,
    )
    from .ocr import display_ocr, evidence_for_frames

    pub = ws.publication
    check_cancelled(cancelled)

    def say(frac: float, msg: str) -> None:
        if report:
            report("report", max(0.0, min(1.0, frac)), msg)

    manifest = ws.manifest()
    previous = pub.previous
    supplied_video = video or manifest.get("video", "")
    path = Path(supplied_video).expanduser() if supplied_video else None
    media = pub.media or (path if path and path.is_file() else None)
    media_sha = (pub.media_sha or file_digest(media)) if media else None
    media_source = next((s for s in previous.get("sources", []) if s["source_id"] == previous.get("source_id")), {})
    detached = media is None and media_source.get("kind") in ("audio", "video")
    same_media = detached or (media_sha is not None and media_sha == media_source.get("sha256"))
    media_kind = (media_source["kind"] if same_media else pub.media_kind)
    if media and media.suffix.lower() in (".wav", ".m4a", ".mp3", ".flac", ".aac", ".ogg", ".opus"):
        media_kind = "audio"
    duration_ms = pub.duration_ms
    if duration_ms is None and same_media:
        duration_ms = previous.get("media_duration_ms")

    subtitle_files = ws.srt_files()
    txt_files = ws.txt_files()
    chosen = pub.transcript or pub.staged_path(srt_path)
    previous_cues = previous.get("cues", [])
    same_track = False
    prior_source = None
    if previous_cues:
        try:
            track_id = previous_cues[0]["transcript_source_id"]
            prior_source = next(s for s in previous["sources"] if s["source_id"] == track_id)
        except (KeyError, StopIteration, TypeError):
            previous_cues = []
            prior_source = None
        if prior_source is not None:
            if not chosen:
                chosen = next((p for p in subtitle_files if file_digest(p) == prior_source["sha256"]), None)
            same_track = chosen is not None and file_digest(chosen) == prior_source["sha256"]
    if chosen is None:
        chosen = next(iter(subtitle_files or txt_files), None)
    if chosen and chosen.resolve().parent != ws.transcript_dir.resolve():
        staged = ws.transcript_dir / chosen.name
        atomic_copy(staged, chosen)
        chosen = staged
    if detached and not previous_cues and chosen:
        same_track = any(s["sha256"] == file_digest(chosen) and s["kind"] in ("subtitle", "text")
                         for s in previous["sources"])
    if detached and not chosen and not previous_cues:
        same_track = not any(s["kind"] in ("subtitle", "text") for s in previous["sources"])
    related = [p for p in [*subtitle_files, *txt_files] if chosen and p.stem == chosen.stem]
    origin = pub.transcript_origin or (previous_cues[0]["origin"] if same_track else "provided_subtitle")

    paths = ws.frame_files()
    frames = []
    by_name = {f.get("compat_name"): f for f in previous.get("frames", [])}
    scan_ranges = pub.scan_ranges
    matching = 0
    processing = list(pub.stages)
    for i, path in enumerate(paths, 1):
        sha = file_digest(path)
        prior = by_name.get(path.name)
        capture = (pub.frame_info or {}).get(path.name)
        index = i
        if capture:
            index = capture.index
            at, precision, clock, reason = (milliseconds(capture.time_sec), capture.precision_ms,
                                            capture.time_source, capture.reason)
        elif prior and prior["sha256"] == sha:
            matching += 1
            at, precision, clock, reason = (prior["at_ms"], prior["precision_ms"],
                                            prior["time_source"], prior["capture_reason"])
        else:
            at, precision, clock, reason = frame_seconds(path.name) * 1000, 1000, "filename", "unknown"
        frames.append(dict(index=index, sec=at / 1000, at_ms=at, name=path.name, path=path,
                           reason=reason, precision_ms=precision, time_source=clock))
    frames.sort(key=lambda f: (f["at_ms"], f["index"], f["name"]))
    matching_frames = matching == len(paths) == len(previous.get("frames", []))
    if pub.frame_info is None:
        if previous and matching_frames and (same_media or not media):
            scan_ranges = previous["evidence_coverage"]["frame_scan_ranges"]
            if same_media:
                processing.extend(s for s in previous["processing"] if s["stage"] == "frames")
        else:
            scan_ranges = None if paths else []
    audio_stage = next((s for s in previous.get("processing", []) if s["stage"] == "audio"), None)
    same_audio = detached or (audio_stage and any(
        file_digest(p) == audio_stage["output_sha256"] for p in ws.audio_files()))
    if same_media and same_track and same_audio and not any(s["stage"] == "asr" for s in processing):
        processing.extend(s for s in previous["processing"] if s["stage"] in ("audio", "asr")
                          and not any(existing["stage"] == s["stage"] for existing in processing))

    if not (media or detached or chosen or paths):
        legacy_path = package_dir(ws) / MATERIALS_INDEX
        if not legacy_path.is_file():
            raise PipelineError("工作区里没有可用字幕、媒体或截图，无法生成素材包")
        index = json.loads(legacy_path.read_text(encoding="utf-8-sig"))
        pub.pack = import_legacy(read_json(legacy_path, bom=True))
        return _write_projection(ws, index)

    before_ocr = len(pub.stages)
    if detached and matching_frames:
        raw_ocr = {f["name"]: {key: by_name[f["name"]][key] for key in OCR_FIELDS} for f in frames}
        processing.extend(s for s in previous["processing"] if s["stage"] == "ocr")
    else:
        raw_ocr = evidence_for_frames(pub, [f["path"] for f in frames],
                                      enabled=media_mode in ("ocr", "vision"), engine=ocr_engine, lang=ocr_lang,
                                      report=lambda _s, frac, msg: say(0.05 + 0.18 * frac, msg))
    pub.ocr = raw_ocr
    for frame in frames:
        frame["ocr"] = raw_ocr[frame["name"]]
    processing.extend(pub.stages[before_ocr:])
    # Segmentation uses the full backend text. Display limits only affect the index.
    group_text = {name: display_ocr(raw, 2**31) for name, raw in raw_ocr.items()}
    groups = group_into_pages(frames, group_text) if frame_dedupe else [[f] for f in frames]
    check_cancelled(cancelled)
    pack = build_pack(
        ws.root, media=media, media_kind=media_kind, media_duration_ms=duration_ms, transcript=chosen,
        recorded_media=media_source if detached else None,
        related=related, origin=origin, frame_inputs=frames, page_starts=[g[0]["at_ms"] for g in groups],
        chunk_ms=max(20, int(chunk_sec or 180)) * 1000,
        segmentation_params={"frame_dedupe": frame_dedupe, "hash_threshold": PAGE_HASH_THRESHOLD,
                             "text_similarity": TEXT_SIM_THRESHOLD},
        scan_ranges=scan_ranges, processing=processing,
    )
    if previous.get("pack_id") == pack["pack_id"]:
        pack["created_at"] = previous["created_at"]
    pub.pack = pack

    frame_by_id = {record["frame_id"]: item for record, item in zip(pack["frames"], frames, strict=True)}
    cues = {cue["cue_id"]: cue for cue in pack["cues"]}
    ocr_map = {name: display_ocr(raw, ocr_max_chars) for name, raw in raw_ocr.items()} if media_mode != "off" else {}
    segments = []
    for segment in pack["segments"]:
        start = segment["start_end_time"]["start_ms"] / 1000
        end = segment["start_end_time"]["end_ms"] / 1000
        items = [frame_by_id[key] for key in segment["frame_ids"]]
        representative = frame_by_id.get(segment["primary_frame_id"])
        clean = {key: " ".join(cues[key]["asr_raw"].splitlines()).strip() for key in segment["cue_ids"]
                 if not cues[key]["suspected_noise"]}
        projected = _make_segment(len(segments) + 1, start, end, [], items, representative,
                                  ocr_map, keep_frames=frames_per_segment)
        projected["evidence_segment_ids"] = [segment["segment_id"]]
        projected["_cues"] = clean
        projected["text"] = "\n\n".join(clean.values())
        segments.append(projected)

    if len(segments) > max_segments:
        segments = _merge_segments(segments, max_segments)
    for seg in segments:
        seg.pop("_cues")
        if max_chars_per_segment > 0:
            seg["text"] = seg["text"][:max_chars_per_segment]
    domain = pack["evidence_coverage"]["domain_end_ms"] / 1000
    fallback = chosen.stem if chosen else (media.stem if media else ws.name)
    prior_index_path = package_dir(ws) / MATERIALS_INDEX
    frozen = (json.loads(prior_index_path.read_text(encoding="utf-8")) if
              previous.get("pack_id") == pack["pack_id"] and prior_index_path.is_file() else {})
    engine_used = next((raw["ocr_backend"]["name"] for raw in raw_ocr.values()
                        if raw["ocr_status"] in ("ok", "empty")), "")
    index = {
        "title": title or manifest.get("title") or frozen.get("title") or re.sub(r"^\d+-\d+\.", "", fallback),
        "video_path": frozen.get("video_path", "") if detached else _relative_input(media, ws),
        "video_url": video_url or manifest.get("video_url", ""),
        "transcript_path": _relative_input(chosen, ws),
        "workspace": frozen.get("workspace", ws.name),
        "duration_sec": round(domain, 1),
        "duration_text": hhmmss(duration or domain),
        "frame_count": len(frames),
        "segment_count": len(segments),
        "segmentation": pack["segments"][0]["segmentation_method"] if segments else "time",
        "media_mode": media_mode,
        "ocr_engine": engine_used,
        "generated_at": frozen.get("generated_at") or pack["created_at"].replace("T", " ").removesuffix("Z"),
        "sample_frames": [
            {"index": f["index"], "time_sec": round(f["sec"], 1), "time_text": hhmmss(f["sec"]),
             "path": f"frames/{f['name']}", "reason": f["reason"]}
            for f in frames[:: max(1, len(frames) // 8)][:8]
        ],
        "segments": segments,
    }
    say(0.30, f"素材包完成：{len(segments)} 段 / {len(frames)} 张截图 → {PACKAGE_DIR}/")
    if index == frozen and (materials := package_dir(ws) / MATERIALS_MD).is_file():
        return {"dir": materials.parent, "materials_md": materials, "index_path": prior_index_path, "index": index}
    return _write_projection(ws, index)


def _relative_input(path: Path | None, ws: Workspace) -> str:
    if path is None:
        return ""
    resolved = path.resolve()
    for root in (ws.root, ws.publication.root):
        if root.resolve() in resolved.parents:
            return resolved.relative_to(root.resolve()).as_posix()
    return ""


def _write_projection(ws: Workspace, index: dict) -> dict:
    from .evidence import atomic_copy

    out_dir = package_dir(ws)
    md_path = out_dir / MATERIALS_MD
    index_path = out_dir / MATERIALS_INDEX
    atomic_copy(md_path, _render_materials_md(index, ws).encode("utf-8"))
    atomic_copy(index_path, json.dumps(index, ensure_ascii=False, indent=2).encode("utf-8"))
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
             "path": f"frames/{f['name']}", "name": f["name"], "reason": f["reason"],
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
        frames = left["frames"] + right["frames"]
        image = left.get("image") or right.get("image") or ""
        cues = {**left["_cues"], **right["_cues"]}
        merged = {
            **left,
            "end": right["end"],
            "end_text": right["end_text"],
            "image": image,
            "image_time": left["image_time"] if left.get("image") else right["image_time"],
            "title_hint": left["title_hint"] or right["title_hint"],
            "text": "\n\n".join(cues.values()),
            "screen_text": (left.get("screen_text", "") + " " + right.get("screen_text", "")).strip()[:1200],
            "frames": frames,
            "_cues": cues,
            "evidence_segment_ids": left["evidence_segment_ids"] + right["evidence_segment_ids"],
        }
        items[best:best + 2] = [merged]
    for i, seg in enumerate(items, start=1):
        seg["segment_id"] = i
    return items


# ---------------------------------------------------------------- 渲染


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

    for i, seg in enumerate(index.get("segments", []), 1):
        if not isinstance(seg, dict):
            continue
        page = seg.get("segment_id", i)
        start_text, end_text = seg.get("start_text", ""), seg.get("end_text", "")
        title = f"页 {page}：{start_text} - {end_text}"
        if seg.get("title_hint"):
            title += f" ｜ {seg['title_hint']}"
        lines += [f"### {title}", ""]
        if seg.get("image"):
            caption = re.sub(r"[\[\]<>|]+", " ", str(seg.get("title_hint") or "")).strip()
            caption = re.sub(r"\s+", " ", caption)[:50] or f"{seg.get('image_time', start_text)} 画面"
            lines += [
                f"![图{page}：{caption}](frames/{seg['image']})",
                "",
            ]
        if seg.get("screen_text"):
            lines += ["**画面文字（OCR 原文）**", "", f"> {seg['screen_text'][:800]}", ""]
        if seg.get("text"):
            lines += ["**这一页讲的话**", ""]
            for paragraph in str(seg["text"]).split("\n\n"):
                if paragraph.strip():
                    lines += [paragraph.strip(), ""]
        others = [f for f in (seg.get("frames") or []) if isinstance(f, dict) and
                  f.get("name") and f["name"] != seg.get("image")]
        if others:
            lines += ["其他截图：" + "、".join(f"`frames/{f['name']}`" for f in others[:6]), ""]

    lines += ["## 四、全部截图索引", ""]
    for i, seg in enumerate(index.get("segments", []), 1):
        if not isinstance(seg, dict):
            continue
        for f in seg.get("frames") or []:
            if not isinstance(f, dict) or not f.get("name"):
                continue
            tag = "主图" if f["name"] == seg.get("image") else ""
            lines.append(f"- {f.get('time_text', '')} → `frames/{f['name']}`"
                         f"（页 {seg.get('segment_id', i)}{'，' + tag if tag else ''}）")
    lines.append("")
    return "\n".join(lines)

