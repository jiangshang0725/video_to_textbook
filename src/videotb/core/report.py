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

from . import Cancelled, PipelineError, ReportFn, noop_report
from . import generation as gen
from . import materials_package as pkg
from .llm import LLMClient
from .presets import DeliveryPlan, check_export_capabilities, resolve_presets
from .router import route as route_video
from .templates import CUSTOM_ID, list_templates, load_template
from .validate import save_report as save_validation_report
from .validate import validate_output
from .workspace import Workspace

ENGINES = ("doc", "structured")


def generate_report(
    ws: Workspace, *, audience_preset: str | list[str] = "auto",
    delivery_plan: tuple[DeliveryPlan, ...] | None = None, **options,
) -> dict:
    """Publish the inputs, then replace the report only after validation passes."""
    from .publication import stage_workspace

    if delivery_plan is None:
        delivery_plan = resolve_presets(
            audience_preset, template_id=options.get("template_id"), export=options.get("export", "auto"),
            engine=options.get("engine", "doc"), media_mode=options.get("media_mode", "ocr"),
            pdf=options.get("pdf", True), pdf_explicit="pdf" in options,
        )
        check_export_capabilities(delivery_plan)
    audience = [item.audience_preset for item in delivery_plan]

    with stage_workspace(ws, options.get("cancelled")) as pub:
        standalone = ws.publication is None
        if options.get("srt_path") is not None:
            options["srt_path"] = pub.staged_path(options["srt_path"])
        try:
            if delivery_plan and pub.previous.get("release_sha256") and pub.transcript is None and (
                    options.get("srt_path") is None and pub.frame_info is None):
                from .delivery_publication import generate_deliveries
                from .evidence import read_json
                from .publication import release_snapshot

                _, _, files, _, _, _ = release_snapshot(pub.root, pub.previous)
                index = read_json(files["ai_input_package/materials_index.json"][0], bom=True)
                pub.pack = pub.previous
                pub.evidence_published = True
                result = generate_deliveries(pub.root, pub.pack, index, delivery_plan, options)
            else:
                result = _generate_report(pub.workspace, **options, delivery_plan=delivery_plan)
            validation = result.get("validation") or {}
            passed = validation.get("passed") is not False
            if delivery_plan:
                pub.maintenance_due = True
                status = "canceled" if result.get("canceled") else "done" if passed else "error"
                summary = dict(delivery_attempts=result["delivery_attempts"], audience_preset=audience)
                pub.save_manifest(status=status, error="" if passed else validation_error(validation),
                                  compare_report=False, **summary)
                return result
            if passed:
                pub.commit_report(result)
                pub.report_attempt(options)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - report errors leave published evidence available
            if not pub.evidence_published:
                raise
            pub.report_attempt(options, [str(exc)])
            if standalone:
                pub.save_manifest(status="error", error=str(exc)[:1000], audience_preset=audience,
                                  delivery_attempts=[])
            if isinstance(exc, PipelineError):
                raise
            raise PipelineError(f"报告生成失败：{exc}") from exc
        if not passed:
            pub.report_attempt(options, validation.get("errors", []))
            # The failed attempt returns diagnostics without links to discarded files.
            validation["report"] = ""
            for key in ("markdown", "target", "notebook", "raw", "pdf", "project"):
                result[key] = ""
            result.update(deliverables=[], artifacts=[])
            if standalone:
                pub.save_manifest(status="error", error=validation_error(validation), audience_preset=audience,
                                  delivery_attempts=[])
        elif standalone:
            source = {"video": str(pub.media)} if pub.media else {}
            pub.save_manifest(status="done", error="", report=result, audience_preset=audience,
                              delivery_attempts=[], **source)
        if standalone:
            return pub.rebase(result)
        return result


def validation_error(validation: dict) -> str:
    return "报告校验未通过：" + "；".join((validation.get("errors") or [])[:3])


def _generate_report(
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
    ocr_lang: str = "",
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
    academic_draft: dict | None = None,
    delivery_plan: tuple[DeliveryPlan, ...] = (),
) -> dict:
    """生成报告，返回结果摘要（含产物路径、路由、校验结论）。"""
    custom_template = None
    if template_id and CUSTOM_ID.fullmatch(template_id):
        try:
            custom_template = load_template(template_id)
        except FileNotFoundError as exc:
            raise PipelineError(str(exc)) from exc
        if llm is None:
            raise PipelineError("自定义模板需要调用模型，请关闭离线整理并配置模型服务")
        engine = "doc"
        mode = "doc"
    if engine not in ENGINES:
        engine = "doc"
    if media_mode == "vision" and engine != "structured":
        raise PipelineError(
            "vision（多模态看图）目前只支持 structured 引擎；"
            "请在界面切换引擎，或选择 OCR。")
    if engine == "structured" and template_id not in (None, "", "auto", "course", "lecture", "lab"):
        raise PipelineError(
            f"structured 引擎只支持 course/lecture/lab，当前模板是 {template_id}；"
            "请改用 doc 引擎或选择兼容模板。")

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
    pub = ws.publication
    video_path = pub.media or (Path(video).expanduser() if video else Path(ws.manifest().get("video") or ""))
    if pub.frame_info is None and video_path.is_file():
        from .evidence import file_digest, milliseconds

        source_sha = pub.media_sha or file_digest(video_path)
        pub.media, pub.media_sha = video_path, source_sha
        previous_frames = next((s for s in pub.previous.get("processing", []) if s["stage"] == "frames"), None)
        previous_source = next((s for s in pub.previous.get("sources", [])
                                if s["source_id"] == pub.previous.get("source_id")), {})
        known_empty = (previous_source.get("sha256") == source_sha and not pub.previous.get("frames")
                       and (previous_source.get("kind") == "audio" or
                            previous_frames and previous_frames["status"] in ("ok", "disabled")))
        different_source = previous_source.get("kind") in ("audio", "video") and (
            previous_source["sha256"] != source_sha)
        if different_source or (not ws.frame_files() and not known_empty):
            say(0.02, "工作区没有截图，先抽帧…")
            from .frames import extract_frames  # noqa: PLC0415
            from .media import probe_video  # noqa: PLC0415
            from .preprocess import cached_frames

            try:
                meta = probe_video(video_path)
                has_video = meta.get("has_video")
                if meta.get("duration"):
                    pub.duration_ms = milliseconds(meta["duration"])
            except PipelineError:
                has_video = True          # 探不出来就按有画面处理，让 ffmpeg 自己报错
            pub.media = video_path
            pub.media_kind = "video" if has_video else "audio"
            if not has_video:
                for path in ws.frame_files():
                    path.unlink()
                pub.frame_info, pub.scan_ranges = {}, []
                say(0.05, "输入是纯音频，没有画面可抽；讲义按字幕整理")
            else:
                cached_frames(
                    pub, video_path, source_sha, extract_frames,
                    fixed_interval_sec=frame_interval,
                    scene_threshold=scene_threshold,
                    min_gap_sec=min_gap,
                    scene_check_step=scene_check_step,
                    save_width=save_width,
                    jpeg_quality=jpeg_quality,
                    enable_scene_detect=scene_detect,
                    limit_seconds=limit_seconds,
                    report=report or noop_report,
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
        ocr_lang=ocr_lang,
        ocr_max_chars=ocr_max_chars,
        frame_dedupe=frame_dedupe,
        srt_path=srt_path,
        report=report,
        cancelled=cancelled,
    )
    pub.commit()
    index = package["index"]
    if delivery_plan:
        from .delivery_publication import generate_deliveries

        return generate_deliveries(pub.root, pub.pack, index, delivery_plan,
                                   dict(llm=llm, title=title, report=report, cancelled=cancelled,
                                        max_tokens=max_tokens, academic_draft=academic_draft, repair=repair,
                                        media_mode=media_mode))

    if engine == "structured":
        from . import report_structured

        result = report_structured.generate_report(
            ws, template_id=template_id or "course", chunk_sec=chunk_sec * 2,
            max_chunks=max(1, min(30, max_segments // 3 or 3)), workers=2,
            llm=llm, srt_path=srt_path, title=title, video=video, video_url=video_url,
            duration=duration, media_mode=media_mode, ocr_engine=ocr_engine, projection=index,
            vision_frames=vision_frames, ocr_max_chars=ocr_max_chars, frame_dedupe=frame_dedupe,
            report=report, cancelled=cancelled,
        )
        result["engine"] = "structured"
        return result

    frame_warning = ""
    if not index.get("frame_count"):
        frame_warning = ("工作区没有截图：本次讲义只有文字，没有画面内容；"
                         "先跑一次抽帧（run --action frames 或完整流程）再生成")
        say(0.31, frame_warning)

    # ── 2. 路由 ─────────────────────────────────────────────
    route_result = route_video(index, llm=None if custom_template else llm, export=export,
                               template_id=template_id, report=report, cancelled=cancelled)
    if custom_template:
        route_result["template_id"] = custom_template.template_id
        route_result["recommended_export_type"] = custom_template.export_type if export in ("", "auto") else export
        route_result["need_code_cells"] = custom_template.canonical_export == "ipynb"
        route_result["need_project_structure"] = custom_template.canonical_export == "project"
    (package["dir"] / pkg.ROUTE_RESULT).write_text(
        json.dumps(route_result, ensure_ascii=False, indent=2), encoding="utf-8")
    say(0.34, f"路由：{route_result['video_type']} → 模板 {route_result['template_id']}"
              f"（{route_result['recommended_export_type']}）")

    template = custom_template or load_template(route_result["template_id"])
    # 模型档位：弱模型走分页 + 裁素材，强模型一次成文
    from .adapt import TIERS, detect as detect_profile, for_tier  # noqa: PLC0415

    prof = (for_tier(profile) if profile in TIERS
            else detect_profile(llm.cfg.model if llm else "", llm.cfg.base_url if llm else ""))
    if prof.trim_prompt:
        max_chars_per_segment = min(max_chars_per_segment, prof.page_chars)
    narration = (gen.narration_index(index, max_chars=max_chars_per_segment)
                 if llm is not None and template.template_id == gen.DETAILED_TEMPLATE_ID else None)
    if mode == "auto":
        # 页数多的时候即便模型再强也走分页：一次写 30 页必然漏页（实测只写出第 1 页）
        pages = int(index.get("segment_count") or 0)
        mode = "paged" if (prof.paged or pages > 16) else "doc"
        if narration and prof.tier != "tiny" and narration["segment_count"] <= 8:
            mode = "doc"
    max_segments = max(6, min(max_segments, prof.max_pages))
    workers = max(1, min(workers, prof.workers))
    if llm is not None:
        say(0.33, f"模型档位：{prof.describe()}")

    # Notebook / LaTeX / 工程类产物必须「一次成文」，分页装配给不出来
    if template.canonical_export in ("ipynb", "project", "tex") and mode == "paged":
        mode = "doc"

    timed_notes = narration is not None and mode == "doc"
    if timed_notes:
        index = narration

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
        defer_derivatives=True,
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
    need_images = want_images and wants_images and not template.custom
    if not template.custom:
        _apply_figures(output, index, say, timed_only=timed_notes)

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
            if timed_notes or template.custom:
                messages, _, _ = gen.build_messages(template, route_result, index,
                                                    max_segments=max_segments,
                                                    max_chars_per_segment=max_chars_per_segment)
                messages[-1]["content"] += "\n\n上一稿的校验问题，请重新生成完整正文并修正：\n" + "\n".join(
                    validation["errors"][:12])
                fixed = llm.chat(messages, max_tokens=max_tokens, cancelled=cancelled)
            else:
                fixed = gen.repair(before_raw, validation["errors"], template, route_result, llm,
                                   max_tokens=max_tokens, cancelled=cancelled)
            Path(output["raw_path"]).write_text(fixed, encoding="utf-8")
            if output.get("assembled") and is_md:
                fixed = gen.clean_markdown(fixed)
            if output.get("hidden_export_type", output["export_type"]) == "ipynb":
                target.write_text(json.dumps(gen._as_notebook(fixed), ensure_ascii=False, indent=1),
                                  encoding="utf-8")
            elif output.get("hidden_export_type", output["export_type"]) == "tex":
                target.write_text(gen.clean_tex(fixed), encoding="utf-8")
            else:
                target.write_text(gen.clean_markdown(fixed), encoding="utf-8")
                if is_md and not template.custom:
                    # 修稿会重新长出空壳小节，也要重新对齐结构 + 重出 tex/pdf
                    text_fixed, added, skipped = gen.ensure_sections(
                        target.read_text(encoding="utf-8", errors="ignore"), template, index)
                    text_fixed, dropped = gen.strip_empty_sections(text_fixed)
                    target.write_text(text_fixed, encoding="utf-8")
                    skipped_sections = skipped
                    if added or dropped:
                        validation["warnings"].append(
                            "修复后重新对齐小节：" + "、".join(added + dropped))
            if not template.custom:
                _apply_figures(output, index, timed_only=timed_notes)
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
            target.write_text(before_target, encoding="utf-8")
            Path(output["raw_path"]).write_text(before_raw, encoding="utf-8")
            validation = before_validation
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
                                         need_images=need_images,
                                         skip_sections=skipped_sections)

    from .publication import fix_report_figures

    if validation["passed"]:
        fix_report_figures(ws, target)
        validation = validate_output(target, template, index, warnings=validation["warnings"],
                                     need_images=need_images, skip_sections=skipped_sections)

    if validation["passed"] and target.suffix == ".tex" and pdf and output.get("native_tex"):
        validation["warnings"].append("模型返回的 LaTeX 源码需要先审阅，已跳过自动 PDF 编译")
    elif validation["passed"] and target.suffix == ".tex" and pdf:
        from .exporters import compile_tex

        pdf_path, log = compile_tex(target)
        if pdf_path:
            output["artifacts"].append({"kind": "pdf", "path": str(pdf_path)})
        else:
            validation["warnings"].append(f"PDF 编译未成功：{log.strip()[-200:] or '未知原因'}")

    if (validation["passed"] and output["hidden_export_type"] == "markdown"
            and output["export_type"] != "ipynb" and (pdf or output["export_type"] == "tex")):
        derived, derive_warnings = gen.write_derived(
            target.read_text(encoding="utf-8"), Path(output["dir"]),
            index.get("title") or template.name, pdf=pdf,
            author=f"视频讲义 · {template.name}")
        output["artifacts"].extend(derived)
        validation["warnings"].extend(derive_warnings)

    if validation["passed"] and output["hidden_export_type"] == "project":
        project = Path(output["dir"]) / gen.PROJECT_DIR
        for artifact in sorted(project.rglob("*")):
            if artifact.is_file() and artifact.suffix.lower() in (".md", ".markdown", ".ipynb", ".tex"):
                fix_report_figures(ws, artifact)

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

    notebook_path = next((a["path"] for a in output.get("artifacts", [])
                          if a.get("kind") == "ipynb"), "")
    primary = notebook_path if output.get("export_type") == "ipynb" and notebook_path \
        else str(output["target_path"])
    if output.get("export_type") in ("tex", "project"):
        primary = next((artifact["path"] for artifact in output.get("artifacts", [])
                        if artifact.get("kind") == output["export_type"]), primary)
    report_path = save_validation_report(
        validation, Path(output["dir"]) / "validation_report.json")
    say(0.96, "校验：" + ("通过" if validation["passed"] else
                          f"{len(validation['errors'])} 个问题"))
    say(1.0, f"完成：{output['target_path'].relative_to(ws.root).as_posix()}")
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


def _apply_figures(output: dict, index: dict, say=None, *, timed_only: bool = False) -> None:
    """模型漏图就按页补回（确定性），只处理 markdown 产物。"""
    if Path(output["target_path"]).suffix.lower() != ".md":
        return
    path = Path(output["target_path"])
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return
    new_text, inserted, leftover = gen.ensure_figures(text, index, timed_only=timed_only)
    new_text = gen.normalize_image_paths(new_text)
    if new_text == text:
        return
    path.write_text(new_text, encoding="utf-8")
    output.setdefault("warnings", []).append(
        f"模型漏图：已按页补回 {inserted} 张正文图"
        + (f"，另有 {leftover} 张收到附录" if leftover else ""))
    if say:
        say(0.91, f"按页补图：{inserted} 张" + (f"（附录 {leftover}）" if leftover else ""))


