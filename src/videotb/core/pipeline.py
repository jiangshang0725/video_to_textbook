# -*- coding: utf-8 -*-
"""流水线编排：把各步骤串起来，并把各阶段进度归一化到 0~1。

动作（action）：
    full        完整流水线：音频 → 转写 → 抽帧 → 粗稿 → 教材初稿 →（报告）
    transcribe  只做音频 + 转写
    frames      只抽帧
    rough       用已有字幕/截图重生成 rough.md / rough_slides.md
    materials   用已有素材重生成 materials.md
    report      用大模型把粗稿整理成固定格式报告 report.md / report.json
"""

from __future__ import annotations

import json
import time
from pathlib import Path

from ..config import Settings, load_settings
from . import Cancelled, PipelineError, ReportFn
from .frames import extract_frames
from .markdown import generate_materials
from .media import extract_audio, probe_video
from .presets import DeliveryPlan, check_export_capabilities, resolve_presets
from .rough import build_rough
from .transcribe import transcribe
from .workspace import Workspace

STAGE_LABELS = {
    "prepare": "准备",
    "download": "下载视频",
    "audio": "抽取音频",
    "transcribe": "语音转写",
    "frames": "抽取截图",
    "rough": "生成粗稿",
    "markdown": "教材初稿",
    "ocr": "识别画面文字",
    "report": "整理报告",
}

ACTIONS = ("download", "full", "transcribe", "frames", "rough", "materials", "report")

# 每个动作里各阶段的相对耗时权重（进度条按此分配，跑哪个动作就是完整的 0~100%）
ACTION_WEIGHTS: dict[str, dict[str, float]] = {
    "full": {"prepare": 1, "download": 6, "audio": 8, "transcribe": 40, "frames": 34,
             "rough": 4, "markdown": 4, "report": 20},
    "download": {"prepare": 1, "download": 60},
    "transcribe": {"prepare": 1, "audio": 8, "transcribe": 60},
    "frames": {"prepare": 1, "frames": 60},
    "rough": {"prepare": 1, "rough": 30},
    "materials": {"prepare": 1, "rough": 6, "markdown": 24},
    "report": {"prepare": 1, "report": 60},
}


def stage_spans(action: str, *, with_report: bool = False) -> dict[str, tuple[float, float]]:
    """按动作计算每个阶段的 (起点, 终点)，保证进度从 0 走到 1。"""
    weights = dict(ACTION_WEIGHTS.get(action, ACTION_WEIGHTS["full"]))
    if not with_report:
        weights.pop("report", None)
    total = sum(weights.values()) or 1.0
    spans: dict[str, tuple[float, float]] = {}
    cursor = 0.0
    for stage, weight in weights.items():
        span = weight / total
        spans[stage] = (cursor, min(1.0, cursor + span))
        cursor += span
    return spans



def _describe_progress(report: ReportFn | None, action: str, *, with_report: bool = False):
    """把阶段内进度映射成全局进度。"""
    if report is None:
        return lambda stage, frac, msg: None

    spans = stage_spans(action, with_report=with_report)

    def inner(stage: str, frac: float, msg: str) -> None:
        lo, hi = spans.get(stage, (0.0, 1.0))
        report(stage, lo + (hi - lo) * max(0.0, min(1.0, frac)), msg)

    return inner


def _write_manifest(ws: Workspace, settings: Settings, *, status: str, extra: dict | None = None) -> None:
    data = {}
    try:
        old = json.loads((ws.root / "manifest.json").read_text(encoding="utf-8"))
        if isinstance(old, dict):
            data.update(old)
    except (OSError, json.JSONDecodeError):
        pass
    data.update({
        "title": settings.title,
        "video": settings.video,
        "video_url": settings.video_url,
        "status": status,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "settings": settings.redacted_dict(),
        "frames": len(ws.frame_files()),
        "markdown": sorted(p.name for p in ws.root.glob("*.md")),
    })
    if extra:
        data.update(extra)
    if status != "error":
        data.pop("error", None)
    if status in ("running", "error", "canceled"):
        for key in ("report", "steps", "elapsed", "report_skipped"):
            data.pop(key, None)
    elif status == "done" and not (extra or {}).get("report"):
        # download/transcribe 等只完成一部分的动作不应继承上次的报告摘要。
        data.pop("report", None)
        if not (extra or {}).get("report_skipped"):
            data.pop("report_skipped", None)
    (ws.root / "manifest.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def validate_report_config(settings: Settings, action: str, *, pdf_explicit: bool = False) -> tuple[DeliveryPlan, ...]:
    """在下载/转写/抽帧之前拒绝明显不兼容的报告配置。"""
    wants_report = action == "report" or (action == "full" and settings.auto_report)
    if not wants_report:
        return ()
    plan = resolve_presets(settings.audience_preset, template_id=settings.report_template,
                           export=settings.report_export, engine=settings.report_engine,
                           media_mode=settings.media_mode, pdf=settings.report_pdf, pdf_explicit=pdf_explicit)
    if plan:
        check_export_capabilities(plan)
        return plan
    if settings.media_mode == "vision" and settings.report_engine != "structured":
        raise PipelineError("vision 仅支持 structured 引擎；请切换引擎或选择 OCR")
    if (settings.report_engine == "structured"
            and settings.report_template not in ("", "auto", "course", "lecture", "lab")):
        raise PipelineError("structured 引擎只支持 course/lecture/lab 模板")
    if (settings.report_template.startswith("custom_")
            and settings.report_offline):
        raise PipelineError("自定义模板需要调用模型，请关闭离线整理")
    return ()


def mark_status(settings: Settings, status: str, *, error: str = "") -> None:
    """把失败/取消状态写进工作区，避免旧 manifest 继续显示 done。"""
    try:
        out_dir = settings.out_dir()
        if not out_dir.is_dir():
            return
        from .evidence import CURRENT, atomic_copy
        from .publication import pending_sync, write_lock

        ws = Workspace(out_dir)
        with write_lock(out_dir):
            if (out_dir / CURRENT).is_file():
                # Job status can change independently of the last complete release.
                data = ws.manifest()
                data.update(status="committed_pending_sync" if pending_sync(out_dir) else status, error=error[:1000],
                            updated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                atomic_copy(out_dir / "manifest.json",
                            json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
            else:
                _write_manifest(ws, settings, status=status, extra={"error": error[:1000]})
    except Exception:  # noqa: BLE001 - 状态写入失败不能覆盖原始异常
        pass


def run(
    settings: Settings | None = None,
    action: str = "full",
    *,
    report: ReportFn | None = None,
    cancelled=None,
    delivery_plan: tuple[DeliveryPlan, ...] | None = None,
) -> dict:
    """执行一次流水线，返回结果摘要。"""
    settings = settings or load_settings()
    if action not in ACTIONS:
        raise PipelineError(f"未知动作：{action}（可选 {'/'.join(ACTIONS)}）")
    if delivery_plan is None:
        delivery_plan = validate_report_config(settings, action)
    ws = Workspace(settings.out_dir())
    if action == "download":
        return _run(settings, action, ws, report=report, cancelled=cancelled, delivery_plan=delivery_plan)

    from .publication import stage_workspace

    with stage_workspace(ws, cancelled) as pub:
        result = _run(settings, action, pub.workspace, report=report, cancelled=cancelled, delivery_plan=delivery_plan)
        result = pub.rebase(result)
        if report and result["status"] == "done":
            report("done", 1.0, f"全部完成，用时 {result['elapsed']:.1f}s")
        return result


def _source_video(settings: Settings, ws: Workspace, action: str) -> Path | None:
    """Re-processing actions must use the media recorded by the workspace."""
    video = settings.effective_video()
    if action in ("report", "materials", "rough"):
        recorded = ws.manifest().get("video")
        if recorded:
            return Path(recorded).expanduser()
        if ws.publication and ws.publication.previous.get("release_sha256"):
            return None
    return video


def _run(settings: Settings, action: str, ws: Workspace, *, report, cancelled,
         delivery_plan: tuple[DeliveryPlan, ...]) -> dict:

    want_report = action == "report" or (action == "full" and settings.auto_report)
    audience = [item.audience_preset for item in delivery_plan]
    prog = _describe_progress(report, action, with_report=want_report)

    def check() -> None:
        if cancelled is not None and cancelled():
            raise Cancelled("任务被取消")

    t0 = time.time()
    steps: list[str] = []

    video = _source_video(settings, ws, action)
    if video is not None:
        settings.video = str(video)
    # 从链接开始：这条视频还没落本地，先下载
    video_url = settings.video_url.strip()
    downloaded: dict = {}
    if action == "download" or (video is None and video_url
                                and action in ("full", "transcribe", "frames")):
        if not video_url:
            raise PipelineError("没有给视频链接：命令行 --url URL，界面填「视频链接」")
        from .download import download as download_video  # noqa: PLC0415

        prog("download", 0.02, f"开始下载：{video_url[:80]}")
        downloaded = download_video(video_url, settings.download_dir_path(),
                                    report=prog, cancelled=cancelled,
                                    cookies_browser=settings.cookies_browser,
                                    max_height=settings.download_max_height)
        settings.video = downloaded["path"]
        video = Path(downloaded["path"])
        steps.append("download")
        if not settings.title.strip():
            settings.title = str(downloaded.get("title") or "")
        prog("download", 1.0, f"已下载 {video.name}"
                              f"（{downloaded.get('size', 0) / 1048576:.0f} MB）")
        check()

    if action == "download":
        if not downloaded:
            raise PipelineError("没有给视频链接：命令行 --url URL，界面填「视频链接」")
        meta = probe_video(video, settings.ffmpeg_path())
        meta["duration_text"] = time.strftime("%H:%M:%S", time.gmtime(meta.get("duration", 0)))
        ws.ensure()
        _write_manifest(ws, settings, status="done", extra={
            "steps": steps, "downloaded": downloaded, "video_path": str(video),
            "duration": meta.get("duration", 0), "elapsed": round(time.time() - t0, 1),
        })
        if report:
            report("done", 1.0, f"下载完成：{video.name}")
        info = ws.info()
        info.update({"steps": steps, "downloaded": downloaded,
                     "video_path": str(video), "video": meta,
                     "elapsed": round(time.time() - t0, 1)})
        return info

    pub = ws.publication
    meta: dict = {}
    if video is not None:
        if not video.exists():
            # 报告/粗稿这些是「拿已有素材再加工」：视频被移走不该让整件事失败
            if action in ("full", "transcribe", "frames"):
                raise PipelineError(f"视频不存在：{video}")
            prog("prepare", 0.5, f"视频不在 {video}，本次只用工作区已有字幕和截图")
        else:
            meta = probe_video(video, settings.ffmpeg_path())
            meta["duration_text"] = time.strftime("%H:%M:%S", time.gmtime(meta.get("duration", 0)))
            prog("prepare", 0.6, f"视频 {meta.get('name')} · {meta.get('duration_text')} · {meta.get('resolution') or '未知分辨率'}")
    if not meta and pub and (duration_ms := pub.previous.get("media_duration_ms")) is not None:
        meta = {"duration": duration_ms / 1000}

    # 校验通过后再建目录，避免参数填错时留下一堆空工作区
    ws.ensure()
    manifest_fields = {"video": str(video) if video else settings.video}
    if want_report:
        manifest_fields["audience_preset"] = audience
    _write_manifest(ws, settings, status="running", extra=manifest_fields)

    # 「自动」项按素材推：抽帧间隔 / 素材页数 / 并发 / 画面通道
    from ..config import autotune  # noqa: PLC0415

    projection = ws.root / "ai_input_package/materials_index.json"
    frozen_index = {}
    if pub.previous and action in ("report", "materials", "rough") and projection.is_file():
        frozen_index = json.loads(projection.read_text(encoding="utf-8-sig"))
    reusable_modes = ("ocr", "off") if delivery_plan else ("ocr", "off", "vision")
    if settings.media_mode == "auto" and frozen_index.get("media_mode") in reusable_modes:
        settings.media_mode = frozen_index["media_mode"]
    tuned = autotune(settings, float(meta.get("duration") or 0.0))

    title = (settings.title.strip() or (meta.get("name") and Path(meta["name"]).stem)
             or frozen_index.get("title") or ws.name)
    prog("prepare", 1.0,
         f"输出目录：{ws.root}" + (f"｜自动参数：{'；'.join(tuned)}" if tuned else ""))
    if settings.limit_seconds:
        # 调试项：只抽前 N 秒画面。字幕仍然是全片，不提醒的话会得到
        # 「11 页板书但只有 1 张截图」这种看起来像 bug 的产物。
        prog("prepare", 1.0,
             f"注意：开了「只处理前 {int(settings.limit_seconds)} 秒」，"
             f"截图只覆盖片头这一小段（字幕仍是全片）")

    srt_path: Path | None = None
    txt_path: Path | None = None
    frames: list = list(_existing_frames(ws)) if action in ("materials", "rough") else []
    from .evidence import atomic_copy, file_digest, milliseconds, require, stage_record
    from .preprocess import cached_asr, cached_audio, cached_frames

    source_sha = None
    using_frozen_delivery_evidence = action == "report" and delivery_plan and pub.previous.get("release_sha256")
    if pub and video is not None and video.is_file() and not using_frozen_delivery_evidence:
        pub.media = video
        pub.media_kind = "audio" if meta.get("has_video") is False else "video"
        pub.duration_ms = milliseconds(meta["duration"]) if meta.get("duration") else None
        source_sha = file_digest(video)
        pub.media_sha = source_sha

    # Preserve the raw input explicitly selected by the caller, including VTT and Whisper JSON.
    if action in ("full", "transcribe"):
        if video is None:
            raise PipelineError("没有指定视频文件")
        check()
        if settings.skip_whisper and settings.transcript:
            src = Path(settings.transcript).expanduser()
            if not src.is_absolute():
                src = settings.workspace_root_path() / src
            if not src.is_file():
                raise PipelineError(f"指定字幕不存在：{src}")
            source = pub.staged_path(src)
            target = ws.transcript_dir / source.name
            if target.resolve() != source.resolve():
                atomic_copy(target, source)
            txt_path = target
            candidates = [src.with_suffix(ext) for ext in (".srt", ".vtt", ".json")]
            srt_src = src if src.suffix.lower() in (".srt", ".vtt", ".json") else next(
                (path for path in candidates if path.is_file()), None)
            if srt_src is not None:
                srt_path = ws.transcript_dir / srt_src.name
                if not srt_path.is_file() or file_digest(srt_path) != file_digest(srt_src):
                    atomic_copy(srt_path, srt_src)
            pub.transcript = srt_path or txt_path
            pub.transcript_origin = "provided_subtitle"
            prog("transcribe", 1.0, f"复用已有字幕：{txt_path.name}")
        else:
            require(source_sha is not None, "缺少主媒体证据")
            audio_path = cached_audio(pub, video, source_sha, settings.ffmpeg_path(), extract_audio, prog)
            txt_path, srt_path = cached_asr(pub, audio_path, settings, transcribe, prog)
        steps.append("transcribe")

    if action in ("full", "frames"):
        if video is None:
            raise PipelineError("没有指定视频文件")
        check()
        if meta and meta.get("has_video") is False:
            for path in ws.frame_files():
                path.unlink()
            pub.frame_info, pub.scan_ranges = {}, []
            pub.stages.append(stage_record("frames", source_sha, "opencv", None,
                                           {"has_video": False}, [source_sha], status="disabled"))
            prog("frames", 1.0, "输入是纯音频，跳过抽帧（字幕和讲义不受影响）")
        else:
            frames = cached_frames(
                pub, video, source_sha, extract_frames, report=prog,
                fixed_interval_sec=settings.fixed_interval,
                scene_threshold=settings.scene_threshold,
                min_gap_sec=settings.min_gap,
                scene_check_step=settings.scene_check_step,
                save_width=settings.save_width,
                jpeg_quality=settings.jpeg_quality,
                enable_scene_detect=settings.enable_scene_detect,
                limit_seconds=settings.limit_seconds,
            )
        steps.append("frames")
    elif action in ("materials", "rough", "report") and not frames:
        frames = list(_existing_frames(ws))

    # A new explicit transcript must not fall back to a stale track from a previous media source.
    if pub.transcript is None:
        if srt_path is None:
            srt_path = next(iter(ws.srt_files()), None)
        if txt_path is None:
            txt_path = next(iter(ws.txt_files()), None) or srt_path

    # ── 粗稿 ─────────────────────────────────────────────
    if action == "rough" and srt_path is None:
        raise PipelineError("工作区里没有带时间轴的字幕（.srt/.vtt/.json），无法生成粗稿")
    if action in ("full", "rough", "materials") and srt_path is not None:
        check()
        build_rough(ws.root, srt_path, window_sec=settings.window_sec,
                    video_url=settings.video_url, report=prog)
        steps.append("rough")

    # ── 教材初稿 ──────────────────────────────────────────
    md_path: Path | None = None
    if action in ("full", "materials"):
        if txt_path is None:
            raise PipelineError("没有可用字幕，先跑转写或指定已有字幕")
        check()
        md_path = generate_materials(
            video_path=video or Path(settings.video or "video.mp4"),
            transcript_path=txt_path,
            frames=frames,
            out_md=ws.root / "materials.md",
            title=title,
            srt_path=srt_path,
            video_url=settings.video_url,
            report=prog,
        )
        steps.append("markdown")

    # ── 报告（大模型整理成固定格式）─────────────────────────
    report_result: dict = {}
    report_skipped = ""
    report_error = ""
    explicit_failure = None
    if want_report:
        check()
        from .report import generate_report, validation_error  # noqa: PLC0415

        try:
            if srt_path is None:
                raise PipelineError(
                    f"工作区 {ws.name} 里没有带时间轴的字幕（.srt/.vtt/.json），报告需要时间轴来分段。"
                    "请选中已有字幕的工作区，或先运行转写。")
            llm = None
            if not settings.report_offline:
                from .llm import LLMClient  # noqa: PLC0415

                llm = LLMClient(settings.llm())
                prog("report", 0.01, f"使用 {settings.api_model} @ {settings.api_base}")
            else:
                prog("report", 0.01, "本地规则整理（未调用大模型）")
            report_result = generate_report(
                ws,
                engine=settings.report_engine,
                template_id=settings.report_template,
                export=settings.report_export,
                llm=llm,
                srt_path=srt_path if pub.transcript is not None else None,
                title=title,
                video=str(video) if video else settings.video,
                video_url=settings.video_url,
                duration=float(meta.get("duration") or 0.0),
                chunk_sec=settings.report_chunk_sec,
                max_segments=settings.report_max_segments,
                max_chars_per_segment=settings.report_max_chars_per_segment,
                frames_per_segment=settings.report_frames_per_segment,
                max_tokens=settings.report_max_tokens,
                mode=settings.report_mode,
                # 「模型档位」是用户在界面上明确选的（tiny/small/medium/large），
                # 不传下去就会被 report 内部按模型名重新猜，选择等于没生效
                profile=settings.report_profile,
                workers=settings.report_workers,
                repair=settings.report_repair,
                pdf=settings.report_pdf,
                media_mode=settings.media_mode,
                ocr_engine=settings.ocr_engine,
                vision_frames=settings.vision_frames,
                ocr_max_chars=settings.ocr_max_chars,
                frame_dedupe=settings.frame_dedupe,
                frame_interval=settings.fixed_interval,
                scene_threshold=settings.scene_threshold,
                min_gap=settings.min_gap,
                scene_check_step=settings.scene_check_step,
                save_width=settings.save_width,
                jpeg_quality=settings.jpeg_quality,
                scene_detect=settings.enable_scene_detect,
                limit_seconds=settings.limit_seconds,
                report=prog,
                cancelled=cancelled,
                delivery_plan=delivery_plan,
            )
            steps.append("report")
            if (validation := report_result.get("validation")) and validation.get("passed") is False:
                report_error = validation_error(validation)
        except Cancelled:
            raise
        except PipelineError as exc:
            if action == "report":
                explicit_failure = exc
                report_error = str(exc)
            else:
                prog("report", 0.9, f"报告已跳过：{exc}")
                report_skipped = str(exc)[:200]
                report_error = f"报告阶段失败：{report_skipped}"
        except Exception as exc:  # noqa: BLE001 - 报告失败不能丢已完成的证据
            wrapped = PipelineError(f"报告阶段异常：{exc}")
            if action == "report":
                explicit_failure = wrapped
                report_error = str(wrapped)
            else:
                prog("report", 0.9, f"报告已跳过：{wrapped}")
                report_skipped = str(wrapped)[:200]
                report_error = f"报告阶段失败：{report_skipped}"

    if not pub.evidence_published:
        from .materials_package import build_package

        if explicit_failure and not (srt_path or txt_path or pub.media or frames or
                                     (ws.root / "ai_input_package/materials_index.json").is_file()):
            raise explicit_failure
        build_package(
            ws, title=title, video=str(video) if video else settings.video,
            video_url=settings.video_url, duration=float(meta.get("duration") or 0),
            chunk_sec=settings.report_chunk_sec, max_segments=settings.report_max_segments,
            max_chars_per_segment=settings.report_max_chars_per_segment,
            frames_per_segment=settings.report_frames_per_segment,
            media_mode=settings.media_mode if action in ("full", "materials", "report") else "off",
            ocr_engine=settings.ocr_engine, ocr_max_chars=settings.ocr_max_chars,
            frame_dedupe=settings.frame_dedupe, report=prog, cancelled=cancelled,
        )
    duration = time.time() - t0
    canceled = report_result.get("canceled", False)
    status = "canceled" if canceled else "error" if report_error else "done"
    _write_manifest(ws, settings, status=status, extra={
        "video": str(video) if video else settings.video,
        "duration": meta.get("duration", 0),
        "resolution": meta.get("resolution", ""),
        "elapsed": round(duration, 1),
        "steps": steps,
        "report": {} if delivery_plan else report_result,
        **({"delivery_attempts": report_result.get("delivery_attempts", [])} if want_report else {}),
        "report_skipped": report_skipped,
        "error": report_error[:1000],
    })
    if pub.evidence_published:
        pub.save_manifest(compare_report=not delivery_plan)
    else:
        pub.commit()
    if want_report and report_error and not report_result and not pub.failure_recorded:
        # Pre-generation failures (for example, model setup) also keep their E.
        pub.report_attempt(dict(engine=settings.report_engine, template_id=settings.report_template,
                                export=settings.report_export, title=title, media_mode=settings.media_mode,
                                max_segments=settings.report_max_segments, chunk_sec=settings.report_chunk_sec),
                           [report_error])
    if explicit_failure:
        raise explicit_failure

    info = pub.original.info()
    if want_report and report_result:
        info["report"] = report_result
    info["elapsed"] = round(duration, 1)
    info["steps"] = steps
    info["report_skipped"] = report_skipped
    info["video"] = meta
    return info


def _existing_frames(ws: Workspace):
    from .frames import FrameInfo, frame_seconds

    return [
        FrameInfo(i, float(frame_seconds(p.name)), p, "existing", "filename", 1000)
        for i, p in enumerate(ws.frame_files(), start=1)
    ]


