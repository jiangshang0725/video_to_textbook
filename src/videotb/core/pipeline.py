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
    data = {
        "title": settings.title,
        "video": settings.video,
        "video_url": settings.video_url,
        "status": status,
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "settings": settings.to_dict(),
        "frames": len(ws.frame_files()),
        "markdown": sorted(p.name for p in ws.root.glob("*.md")),
    }
    if extra:
        data.update(extra)
    (ws.root / "manifest.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def run(
    settings: Settings | None = None,
    action: str = "full",
    *,
    report: ReportFn | None = None,
    cancelled=None,
) -> dict:
    """执行一次流水线，返回结果摘要。"""
    settings = settings or load_settings()
    if action not in ACTIONS:
        raise PipelineError(f"未知动作：{action}（可选 {'/'.join(ACTIONS)}）")

    prog = _describe_progress(
        report, action,
        with_report=(action == "report") or (action == "full" and settings.auto_report),
    )

    def check() -> None:
        if cancelled is not None and cancelled():
            raise Cancelled("任务被取消")

    ws = Workspace(settings.out_dir())
    t0 = time.time()
    steps: list[str] = []

    video = settings.effective_video()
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

    # 校验通过后再建目录，避免参数填错时留下一堆空工作区
    ws.ensure()

    # 「自动」项按素材推：抽帧间隔 / 素材页数 / 并发 / 画面通道
    from ..config import autotune  # noqa: PLC0415

    tuned = autotune(settings, float(meta.get("duration") or 0.0))

    title = settings.title.strip() or (meta.get("name") and Path(meta["name"]).stem) or ws.root.name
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

    # ── 转写阶段 ──────────────────────────────────────────
    if action in ("full", "transcribe"):
        if video is None:
            raise PipelineError("没有指定视频文件")
        audio_path = ws.audio_dir / f"{video.stem}.wav"
        check()
        if action == "transcribe" or not audio_path.exists():
            extract_audio(video, audio_path, report=prog, ffmpeg=settings.ffmpeg_path())
        else:
            prog("audio", 1.0, f"复用已有音频：{audio_path.name}")

        if settings.skip_whisper and settings.transcript:
            src = Path(settings.transcript).expanduser()
            if not src.is_absolute():
                src = settings.workspace_root_path() / src
            if not src.exists():
                raise PipelineError(f"指定字幕不存在：{src}")
            # 把外部字幕复制进工作区，保证产物自包含（报告阶段也靠这里的 srt 分段）
            import shutil  # noqa: PLC0415

            if src.stem != video.stem:
                prog("transcribe", 0.15,
                     f"注意：复用字幕 {src.name} 与视频 {video.name} 不同名，确认没选错文件")
            txt_path = src
            if src.parent.resolve() != ws.transcript_dir.resolve():
                target = ws.transcript_dir / src.name
                if not target.exists() or target.stat().st_size != src.stat().st_size:
                    shutil.copy2(src, target)
                txt_path = target

            # 找同名 srt：先看 X.srt，再按词干匹配，实在没有才退回目录里第一个
            srt_src = src.with_suffix(".srt")
            if not srt_src.exists():
                same = sorted(p for p in src.parent.glob("*.srt") if p.stem == src.stem)
                srt_src = same[0] if same else None
            if srt_src is None:
                others = sorted(src.parent.glob("*.srt"))
                if others:
                    srt_src = others[0]
                    prog("transcribe", 0.3,
                         f"注意：没找到与 {src.name} 同名的 .srt，改用 {srt_src.name}")
            srt_path = None
            if srt_src is not None and srt_src.exists():
                srt_target = ws.transcript_dir / srt_src.name
                if not srt_target.exists() or srt_target.stat().st_size != srt_src.stat().st_size:
                    shutil.copy2(srt_src, srt_target)
                srt_path = srt_target
            prog("transcribe", 1.0, f"复用已有字幕：{Path(txt_path).name}")
        else:
            check()
            txt_path = transcribe(
                audio_path,
                ws.transcript_dir,
                model_name=settings.whisper_model,
                device=settings.device,
                language=settings.language,
                model_dir=settings.whisper_model_dir_path(),
                report=prog,
                cancelled=cancelled,
            )
            srt_path = ws.transcript_dir / f"{audio_path.stem}.srt"
            if not srt_path.exists():
                srt_path = None
        steps.append("transcribe")

    # ── 抽帧阶段 ──────────────────────────────────────────
    if action in ("full", "frames"):
        if video is None:
            raise PipelineError("没有指定视频文件")
        check()
        if meta and meta.get("has_video") is False:
            # 纯音频（wav/mp3）：没有画面可抽，转写和讲义照样能出
            prog("frames", 1.0, "输入是纯音频，跳过抽帧（字幕和讲义不受影响）")
        else:
            frames = extract_frames(
                video,
                ws.frames_dir,
                fixed_interval_sec=settings.fixed_interval,
                scene_threshold=settings.scene_threshold,
                min_gap_sec=settings.min_gap,
                scene_check_step=settings.scene_check_step,
                save_width=settings.save_width,
                jpeg_quality=settings.jpeg_quality,
                enable_scene_detect=settings.enable_scene_detect,
                limit_seconds=settings.limit_seconds,
                report=prog,
                cancelled=cancelled,
            )
        steps.append("frames")
    elif action in ("full", "materials", "rough", "report") and not frames:
        # report 阶段自己会在没截图时补抽帧（见 core/report.py）
        frames = list(_existing_frames(ws))

    # 已有 srt / txt：后续阶段复用
    existing = ws.first_transcript()
    if srt_path is None:
        srt_path = next(iter(ws.srt_files()), None)
    if txt_path is None:
        txt_path = next(iter(ws.txt_files()), None) or existing

    # ── 粗稿 ─────────────────────────────────────────────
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
    want_report = action == "report" or (action == "full" and settings.auto_report)
    report_result: dict = {}
    report_skipped = ""
    if want_report:
        check()
        if srt_path is None:
            raise PipelineError(
                f"工作区 {ws.root.name} 里没有 .srt 字幕，报告需要时间轴来分段。"
                "两种办法：① 在左侧选中刚才转写出来的那个工作区再点「报告」；"
                "② 先跑一次转写（Whisper 会同时输出 srt）。")
        llm = None
        if not settings.report_offline:
            from .llm import LLMClient  # noqa: PLC0415

            llm = LLMClient(settings.llm())
            prog("report", 0.01, f"使用 {settings.api_model} @ {settings.api_base}")
        else:
            prog("report", 0.01, "本地规则整理（未调用大模型）")

        from .report import generate_report  # noqa: PLC0415

        try:
            report_result = generate_report(
                ws,
                engine=settings.report_engine,
                template_id=settings.report_template,
                export=settings.report_export,
                llm=llm,
                srt_path=srt_path,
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
            )
            steps.append("report")
        except Cancelled:
            raise
        except PipelineError as exc:
            # 显式要求生成报告时失败就是失败；完整流程里顺带生成则降级，不拖垮整个任务
            if action == "report":
                raise
            prog("report", 0.9, f"报告已跳过：{exc}")
            report_skipped = str(exc)[:200]

    duration = time.time() - t0
    _write_manifest(ws, settings, status="done", extra={
        "duration": meta.get("duration", 0),
        "resolution": meta.get("resolution", ""),
        "elapsed": round(duration, 1),
        "steps": steps,
        "report": report_result,
        "report_skipped": report_skipped,
    })

    if report:
        report("done", 1.0, f"全部完成，用时 {duration:.1f}s")

    info = ws.info()
    info["elapsed"] = round(duration, 1)
    info["steps"] = steps
    info["video"] = meta
    return info


def _existing_frames(ws: Workspace):
    from .frames import FrameInfo, frame_seconds

    return [
        FrameInfo(i, float(frame_seconds(p.name)), p, "existing")
        for i, p in enumerate(ws.frame_files(), start=1)
    ]


