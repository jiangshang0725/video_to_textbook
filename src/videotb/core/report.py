# -*- coding: utf-8 -*-
"""报告编排：素材包 → 路由 → 整篇生成 → 校验。结构与参考项目对齐。

产物布局::

    <工作区>/
      ai_input_package/
        materials.md          素材正文（课程信息 + 任务说明 + 分段时间轴 + 截图 + 画面文字）
        materials_index.json  结构化索引
        route_result.json     视频类型 / 模板 / 导出格式 / 理由
      target_output/
        _raw_generation.txt   模型原始输出
        lesson.md|.tex|.ipynb 最终产物
        validation_report.json

两种引擎：
    doc         （默认）一次生成整篇文档 —— 内容连贯，接近人写的讲义
    structured  （旧）分段 JSON → 按模板拼装 —— 结构绝对稳定，但段落偏碎
"""

from __future__ import annotations

import json
from pathlib import Path

from . import PipelineError, ReportFn
from . import generation as gen
from . import materials_package as pkg
from .llm import LLMClient
from .router import route as route_video
from .templates import list_templates, load_template
from .validate import save_report as save_validation_report
from .validate import validate_output
from .workspace import Workspace

ENGINES = ("doc", "structured")


def generate_report(
    ws: Workspace,
    *,
    engine: str = "doc",
    template_id: str | None = None,
    export: str = "auto",
    llm: LLMClient | None = None,
    srt_path: Path | None = None,
    title: str = "",
    video: str = "",
    video_url: str = "",
    duration: float = 0.0,
    # 素材包
    chunk_sec: int = 180,
    max_segments: int = 30,
    max_chars_per_segment: int = 1500,
    frames_per_segment: int = 4,
    media_mode: str = "ocr",
    ocr_engine: str = "auto",
    vision_frames: int = 2,
    ocr_max_chars: int = 600,
    frame_dedupe: bool = True,
    # 没有截图时自动抽帧用的参数
    frame_interval: int = 15,
    scene_threshold: float = 0.15,
    min_gap: int = 5,
    scene_check_step: int = 5,
    save_width: int = 1280,
    jpeg_quality: int = 80,
    scene_detect: bool = True,
    limit_seconds: float = 0.0,
    # 生成
    mode: str = "auto",
    profile: str = "auto",
    workers: int = 2,
    max_tokens: int = 6000,
    pdf: bool = True,
    repair: bool = True,
    report: ReportFn | None = None,
    cancelled=None,
) -> dict:
    """生成报告，返回结果摘要（含产物路径、路由、校验结论）。"""
    if engine not in ENGINES:
        engine = "doc"

    if engine == "structured":
        from . import report_structured  # noqa: PLC0415 - 旧引擎按需加载

        result = report_structured.generate_report(
            ws,
            template_id=template_id or "course",
            chunk_sec=chunk_sec * 2,
            max_chunks=max(1, min(30, max_segments // 3 or 3)),
            workers=2,
            llm=llm,
            srt_path=srt_path,
            title=title,
            video=video,
            video_url=video_url,
            duration=duration,
            media_mode=media_mode,
            ocr_engine=ocr_engine,
            vision_frames=vision_frames,
            ocr_max_chars=ocr_max_chars,
            frame_dedupe=frame_dedupe,
            report=report,
            cancelled=cancelled,
        )
        result["engine"] = "structured"
        return result

    # 0 = 自动：直接调本函数（CLI `report`）时没有 pipeline 的 autotune，这里兜一下
    if max_segments <= 0:
        max_segments = 24 if duration <= 900 else 30 if duration <= 2400 else 40
    if chunk_sec <= 0:
        chunk_sec = max(60, int(duration / max(1, max_segments)) or 180)
    if workers <= 0:
        workers = 3

    def say(frac: float, msg: str) -> None:
        if report:
            report("report", max(0.0, min(1.0, frac)), msg)

    # ── 0. 没有截图就先抽帧（否则讲义注定「只有音频」）──────────
    if not ws.frame_files():
        video_path = Path(video).expanduser() if video else Path(ws.manifest().get("video") or "")
        if video_path and video_path.exists():
            say(0.02, "工作区没有截图，先抽帧…")
            from .frames import extract_frames  # noqa: PLC0415
            from .media import probe_video  # noqa: PLC0415

            try:
                has_video = bool(probe_video(video_path).get("has_video"))
            except PipelineError:
                has_video = True          # 探不出来就按有画面处理，让 ffmpeg 自己报错
            if not has_video:
                say(0.05, "输入是纯音频，没有画面可抽；讲义按字幕整理")
            else:
                extract_frames(
                    video_path, ws.frames_dir,
                    fixed_interval_sec=frame_interval,
                    scene_threshold=scene_threshold,
                    min_gap_sec=min_gap,
                    scene_check_step=scene_check_step,
                    save_width=save_width,
                    jpeg_quality=jpeg_quality,
                    enable_scene_detect=scene_detect,
                    limit_seconds=limit_seconds,
                    report=report,
                    cancelled=cancelled,
                )
                say(0.20, f"抽帧完成：{len(ws.frame_files())} 张截图")

    # ── 1. 素材包 ───────────────────────────────────────────
    package = pkg.build_package(
        ws,
        title=title,
        video=video,
        video_url=video_url,
        duration=duration,
        chunk_sec=chunk_sec,
        max_segments=max_segments,
        max_chars_per_segment=max_chars_per_segment,
        frames_per_segment=frames_per_segment,
        media_mode=media_mode,
        ocr_engine=ocr_engine,
        ocr_max_chars=ocr_max_chars,
        frame_dedupe=frame_dedupe,
        srt_path=srt_path,
        report=report,
        cancelled=cancelled,
    )
    index = package["index"]
    frame_warning = ""
    if not index.get("frame_count"):
        frame_warning = ("工作区没有截图：本次讲义只有文字，没有画面内容；"
                         "先跑一次抽帧（run --action frames 或完整流程）再生成")
        say(0.31, frame_warning)

    # ── 2. 路由 ─────────────────────────────────────────────
    route_result = route_video(index, llm=llm, export=export,
                               template_id=template_id, report=report)
    (package["dir"] / pkg.ROUTE_RESULT).write_text(
        json.dumps(route_result, ensure_ascii=False, indent=2), encoding="utf-8")
    say(0.34, f"路由：{route_result['video_type']} → 模板 {route_result['template_id']}"
              f"（{route_result['recommended_export_type']}）")

    template = load_template(route_result["template_id"])

    # 模型档位：弱模型走分页 + 裁素材，强模型一次成文
    from .adapt import TIERS, detect as detect_profile, for_tier  # noqa: PLC0415

    prof = (for_tier(profile) if profile in TIERS
            else detect_profile(llm.cfg.model if llm else "", llm.cfg.base_url if llm else ""))
    if mode == "auto":
        # 页数多的时候即便模型再强也走分页：一次写 30 页必然漏页（实测只写出第 1 页）
        pages = int(index.get("segment_count") or 0)
        mode = "paged" if (prof.paged or pages > 16) else "doc"
    if prof.trim_prompt:
        max_chars_per_segment = min(max_chars_per_segment, prof.page_chars)
    max_segments = max(6, min(max_segments, prof.max_pages))
    workers = max(1, min(workers, prof.workers))
    if llm is not None:
        say(0.33, f"模型档位：{prof.describe()}")

    # Notebook / LaTeX / 工程类产物必须「一次成文」，分页装配给不出来
    if template.canonical_export in ("ipynb", "project", "tex") and mode == "paged":
        mode = "doc"

    # ── 3. 生成 ─────────────────────────────────────────────
    output = gen.generate(
        ws.root, index, route_result, template, llm,
        mode=mode,
        workers=workers,
        page_tokens=prof.page_tokens,
        temperature=prof.temperature,
        thinking_off=prof.thinking_off,
        overview_call=prof.overview_call,
        max_segments=max_segments,
        max_chars_per_segment=max_chars_per_segment,
        max_tokens=max_tokens,
        pdf=pdf,
        export_pref=export,
        report=report,
        cancelled=cancelled,
    )

    # ── 4. 配图兜底 + 校验（不通过就修一次，再删掉坏图引用）──────
    if frame_warning:
        output["warnings"].insert(0, frame_warning)
    want_images = bool(route_result.get("need_images", True))
    # 模板没提截图就只做「一张都没有」的软检查，别为了配图数把教材判死
    prompt_text = template.user_prompt + template.system_prompt
    wants_images = any(k in prompt_text for k in ("截图", "图片", "配图", "画面"))
    need_images = want_images and wants_images
    _apply_figures(output, index, say)

    target = Path(output["target_path"])
    is_md = target.suffix.lower() == ".md"
    skipped_sections = list((output.get("meta") or {}).get("skipped_sections") or [])

    validation = validate_output(target, template, index,
                                 warnings=output["warnings"], need_images=need_images,
                                 skip_sections=skipped_sections)

    # 工程类产物额外校验：README 章节、依赖、Python 语法
    if any(a.get("kind") == "project" for a in output.get("artifacts", [])):
        from .exporters import validate_project_tree  # noqa: PLC0415

        proj_errors, proj_warnings = validate_project_tree(Path(output["dir"]) / gen.PROJECT_DIR)
        validation["errors"].extend(proj_errors)
        validation["warnings"].extend(proj_warnings)
        validation["passed"] = not validation["errors"]
    # 分章讲解稿是代码装配的：让模型「重写全文」只会破坏结构，只补小节不返修
    if (not validation["passed"] and llm is not None and repair
            and not output.get("assembled")):
        say(0.92, f"校验未通过（{len(validation['errors'])} 处），让模型修一次…")
        before_target = target.read_text(encoding="utf-8", errors="ignore")
        before_raw = Path(output["raw_path"]).read_text(encoding="utf-8", errors="ignore")
        before_validation = validation
        try:
            fixed = gen.repair(before_raw, validation["errors"], template, route_result, llm,
                               max_tokens=max_tokens, cancelled=cancelled)
            Path(output["raw_path"]).write_text(fixed, encoding="utf-8")
            if output.get("assembled") and is_md:
                fixed = gen.clean_markdown(fixed)
            if output.get("hidden_export_type", output["export_type"]) == "ipynb":
                target.write_text(json.dumps(gen.to_notebook(fixed), ensure_ascii=False, indent=1),
                                  encoding="utf-8")
            elif output.get("hidden_export_type", output["export_type"]) == "tex":
                target.write_text(gen.clean_tex(fixed), encoding="utf-8")
            else:
                target.write_text(gen.clean_markdown(fixed), encoding="utf-8")
                if is_md:
                    # 修稿会重新长出空壳小节，也要重新对齐结构 + 重出 tex/pdf
                    text_fixed, added, skipped = gen.ensure_sections(
                        target.read_text(encoding="utf-8", errors="ignore"), template, index)
                    text_fixed, dropped = gen.strip_empty_sections(text_fixed)
                    target.write_text(text_fixed, encoding="utf-8")
                    skipped_sections = skipped
                    if added or dropped:
                        validation["warnings"].append(
                            "修复后重新对齐小节：" + "、".join(added + dropped))
                    derived, derive_warnings = gen.write_derived(
                        text_fixed, Path(output["dir"]),
                        index.get("title") or template.name,
                        author=f"视频讲义 · {template.name}", pdf=pdf)
                    output["artifacts"] = [a for a in output.get("artifacts", [])
                                           if a.get("kind") not in ("tex", "pdf")] + derived
                    validation["warnings"].extend(derive_warnings)
            _apply_figures(output, index, None)
            repaired = validate_output(target, template, index,
                                       warnings=list(output["warnings"]),
                                       need_images=need_images,
                                       skip_sections=skipped_sections)
            if len(repaired["errors"]) <= len(before_validation["errors"]):
                validation = repaired
                validation["warnings"].append("已自动修复一轮")
            else:
                # 修复反而更糟：回滚，保留原始版本
                target.write_text(before_target, encoding="utf-8")
                Path(output["raw_path"]).write_text(before_raw, encoding="utf-8")
                validation = before_validation
                validation["warnings"].append("自动修复后问题更多，已回滚到原始输出")
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - 修复失败不影响已经产出的文件
            validation["warnings"].append(f"自动修复失败：{str(exc)[:120]}")

    if is_md:
        text_now = target.read_text(encoding="utf-8", errors="ignore")
        cleaned, removed = gen.drop_missing_images(text_now, target, ws.root)
        if removed:
            target.write_text(cleaned, encoding="utf-8")
            validation["warnings"].append(
                f"已删除 {len(removed)} 处不存在的图片引用：" + "、".join(removed[:3]))
            validation = validate_output(target, template, index,
                                         warnings=validation["warnings"],
                                         skip_sections=skipped_sections)

    # 选了 Notebook：md 在报告阶段被改过（补图/补小节/删坏图），这里按最终 md 重出 ipynb
    want_ipynb = output.get("export_type") == "ipynb" and is_md
    if want_ipynb:
        artifact = gen.write_notebook(target.read_text(encoding="utf-8", errors="ignore"),
                                      Path(output["dir"]))
        output["artifacts"] = [a for a in output.get("artifacts", [])
                               if a.get("kind") != "ipynb"] + [artifact]
        nb_validation = validate_output(Path(artifact["path"]), template, index,
                                       warnings=validation["warnings"])
        if not nb_validation["passed"]:
            validation["passed"] = False
            validation["errors"].extend(nb_validation["errors"])
        say(0.97, f"Notebook：lesson.ipynb（{artifact['cells']} 个单元）")

    report_path = save_validation_report(
        validation, Path(output["dir"]) / "validation_report.json")
    say(0.96, "校验：" + ("通过" if validation["passed"] else
                          f"{len(validation['errors'])} 个问题"))

    say(1.0, f"完成：{output['target_path'].relative_to(ws.root).as_posix()}")

    notebook_path = next((a["path"] for a in output.get("artifacts", [])
                          if a.get("kind") == "ipynb"), "")
    primary = notebook_path if output.get("export_type") == "ipynb" and notebook_path \
        else str(output["target_path"])
    return {
        "engine": "doc",
        "template": template.template_id,
        "template_id": template.template_id,
        "template_name": template.name,
        "export_type": output["export_type"],
        "export_requested": str(export or "auto"),
        "deliverables": [Path(a["path"]).name for a in output.get("artifacts", [])
                         if a.get("kind") in ("markdown", "tex", "pdf", "ipynb", "project")],
        "markdown": str(output["target_path"]),
        "target": primary,
        "notebook": notebook_path,
        "raw": str(output["raw_path"]),
        "materials_md": str(package["materials_md"]),
        "materials_index": str(package["index_path"]),
        "route_result": route_result,
        "validation": {"passed": validation["passed"],
                       "errors": validation["errors"],
                       "warnings": validation["warnings"],
                       "report": str(report_path)},
        "artifacts": output.get("artifacts", []),
        "pdf": next((a["path"] for a in output.get("artifacts", []) if a.get("kind") == "pdf"), ""),
        "project": next((a["path"] for a in output.get("artifacts", []) if a.get("kind") == "project"), ""),
        "chapters": int((output.get("meta") or {}).get("chapters") or 0)
                    or len(index.get("segments", [])),
        "structure": output.get("meta") or {},
        "assembled": bool(output.get("assembled")),
        "segments": len(index.get("segments", [])),
        "chars": len(Path(output["target_path"]).read_text(encoding="utf-8", errors="ignore")),
        "generated_by": "llm" if llm else "local",
        "profile": prof.tier,
        "profile_note": prof.describe(),
        "mode": mode,
        "media": f"{media_mode}" + ("（OCR）" if media_mode in ("ocr", "vision") else ""),
        "usage": llm.usage.to_dict() if llm else {},
        "warnings": validation["warnings"],
        "json": str(package["index_path"]),
    }


def templates_info() -> list[dict]:
    return list_templates()


def _apply_figures(output: dict, index: dict, say=None) -> None:
    """模型漏图就按页补回（确定性），只处理 markdown 产物。"""
    if Path(output["target_path"]).suffix.lower() != ".md":
        return
    path = Path(output["target_path"])
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    new_text, inserted, leftover = gen.ensure_figures(text, index)
    if not (inserted or leftover):
        return
    path.write_text(new_text, encoding="utf-8")
    output.setdefault("warnings", []).append(
        f"模型漏图：已按页补回 {inserted} 张正文图"
        + (f"，另有 {leftover} 张收到附录" if leftover else ""))
    # md 变了，派生出来的 tex/pdf 必须跟着重出，否则交付的 PDF 少图
    kinds = {a.get("kind") for a in output.get("artifacts", [])}
    if kinds & {"tex", "pdf"}:
        derived, derive_warnings = gen.write_derived(
            new_text, Path(output["dir"]), index.get("title") or "讲义",
            author="视频讲义", pdf="pdf" in kinds)
        output["artifacts"] = [a for a in output.get("artifacts", [])
                               if a.get("kind") not in ("tex", "pdf")] + derived
        output.setdefault("warnings", []).extend(derive_warnings)
    if say:
        say(0.91, f"按页补图：{inserted} 张" + (f"（附录 {leftover}）" if leftover else ""))


