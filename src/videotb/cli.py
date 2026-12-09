# -*- coding: utf-8 -*-
"""命令行入口：``videotb`` / ``python -m videotb``。

子命令：
    run      跑流水线（兼容旧 video_to_textbook.py 的全部参数 + 新参数）
    serve    启动 Web UI
    list     列出工作区
    rough    只重建粗稿
"""

from __future__ import annotations

import argparse
import sys
import time
from dataclasses import replace
from pathlib import Path

from .config import (WHISPER_MODELS, Settings, autotune, find_ffmpeg, load_settings,
                     project_root, save_settings)
from .core import PipelineError
from .core.pipeline import ACTIONS, STAGE_LABELS, mark_status, run as run_pipeline, validate_report_config
from .core.presets import PRESET_IDS, REPORT_EXPORTS, PresetError, normalize_audience
from .core.templates import list_templates
from .core.workspace import Workspace, discover, human_size

REPORT_TEMPLATE_IDS = tuple(t["id"] for t in list_templates()) or ("detailed_lecture_notes",)


def _print_config_error(exc: Exception) -> None:
    print(f"[失败] {exc}")
    if isinstance(exc, PresetError):
        for item in exc.allowed:
            formats = ["auto", *item["allowed_exports"]]
            print(f"  {item['id']} 可用模板：{'、'.join(item['compatible_templates'])}；格式：{'、'.join(formats)}")


def _utf8_stdout() -> None:
    """Windows 控制台默认 GBK，进度条的框线字符会报编码错，这里统一成 UTF-8。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


_utf8_stdout()


def _muted_progress(label: str = "") -> None:
    state = {"stage": "", "last": 0.0}

    def report(stage: str, frac: float, message: str) -> None:
        now = time.time()
        if stage != state["stage"] or now - state["last"] > 0.25 or frac >= 1.0:
            state["stage"] = stage
            state["last"] = now
            bar_total = 24
            filled = int(bar_total * max(0.0, min(1.0, frac)))
            bar = "█" * filled + "·" * (bar_total - filled)
            name = STAGE_LABELS.get(stage, stage)
            sys.stdout.write(f"\r[{bar}] {frac * 100:5.1f}%  {name:<8}  {message[:64]:<64}")
            sys.stdout.flush()

    return report  # type: ignore[return-value]


def _cmd_download(args) -> int:
    """``videotb download URL``：只把视频下到本地，不跑后续流程。"""
    from .core import download as dl  # noqa: PLC0415

    info = dl.describe()
    print(f"后端：{info['label']} ｜ {info['hint']}")
    dest = Path(args.out).expanduser() if args.out else load_settings().download_dir_path()
    print(f"目录：{dest}")
    try:
        result = dl.download(args.url, dest, report=_muted_progress(),
                            cookies_browser=args.cookies_browser,
                            max_height=args.max_height)
    except PipelineError as exc:
        sys.stdout.write("\n")
        print(f"[失败] {exc}")
        return 1
    sys.stdout.write("\n")
    print(f"OK: {result['path']}")
    print(f"    标题={result.get('title', '')}  大小={result.get('size', 0) / 1048576:.1f} MB"
          f"  来源={result.get('backend', '')}")
    print(f"    下一步：python app.py run --video \"{result['path']}\" --out <工作区>")
    return 0


def _cmd_report(args) -> int:
    """``videotb report <工作区>``：把已有字幕整理成固定格式报告。"""
    from .core.llm import LLMClient  # noqa: PLC0415
    from .core.report import generate_report  # noqa: PLC0415

    if args.retry_run and (
            any(getattr(args, name) is not None for name in ("template", "engine", "export", "audience", "media"))
            or args.no_pdf):
        print("[失败] 重试沿用原预设、模板、证据和导出组合。要更改这些设置，请新建报告任务。")
        return 1

    overrides = {
        key: value for key, value in {
            "report_template": args.template,
            "audience_preset": args.audience,
            "report_engine": getattr(args, "engine", None),
            "report_mode": getattr(args, "mode", None),
            "report_profile": getattr(args, "profile", None),
            "report_export": getattr(args, "export", None),
            "api_wire": getattr(args, "wire", None),
            "api_provider": getattr(args, "provider", None),
            "api_base": args.api_base,
            "api_key": args.api_key,
            "api_model": args.api_model,
            "report_chunk_sec": getattr(args, "chunk_sec", None),
            "report_max_segments": getattr(args, "max_segments", None),
            "report_max_chars_per_segment": getattr(args, "max_chars", None),
            "report_workers": getattr(args, "workers", None),
            "report_offline": True if args.offline else None,
            "report_repair": False if getattr(args, "no_repair", False) else None,
            "report_pdf": False if getattr(args, "no_pdf", False) else None,
        }.items() if value is not None
    }
    for key, value in {
        "media_mode": getattr(args, "media", None),
        "ocr_engine": getattr(args, "ocr_engine", None),
        "vision_frames": getattr(args, "vision_frames", None),
        "frame_dedupe": False if getattr(args, "no_dedupe", False) else None,
    }.items():
        if value is not None:
            overrides[key] = value

    # 指定了 provider 就按它补全 base/模型/协议（不要被历史配置里的 ollama 默认值盖住）
    if getattr(args, "provider", None):
        from .core.providers import lookup  # noqa: PLC0415

        found = lookup(args.provider)
        if found:
            if not args.api_base and found.get("base"):
                overrides["api_base"] = found["base"]
            if not args.api_model and found.get("model"):
                overrides["api_model"] = found["model"]
            if not getattr(args, "wire", None) and found.get("wire"):
                overrides["api_wire"] = found["wire"]
    if args.online:
        overrides["report_offline"] = False
    try:
        merged = Settings.from_dict({**load_settings().to_dict(), **overrides})
        delivery_plan = () if args.retry_run else validate_report_config(merged, "report", pdf_explicit=args.no_pdf)
    except PipelineError as exc:
        _print_config_error(exc)
        return 1
    autotune(merged)

    ws = Workspace(Path(args.out).expanduser().resolve())
    if not ws.root.is_dir():
        print(f"工作区不存在：{ws.root}")
        return 1
    merged.out = str(ws.root)
    merged.video = ws.manifest().get("video", merged.video)
    if args.retry_run:
        from .core.delivery_publication import DeliveryConflict, retry_delivery, retry_record

        try:
            record = retry_record(ws.root, args.retry_run)
            llm = None if merged.report_offline else LLMClient(merged.llm())
            result = retry_delivery(ws, record, dict(llm=llm, report=_muted_progress()))["report"]
        except (PipelineError, DeliveryConflict, FileNotFoundError) as exc:
            _print_config_error(exc)
            return 1
        _print_deliveries(ws.root, result)
        return 0 if result["validation"]["passed"] else 1
    if not ws.srt_files():
        print(f"工作区 {ws.root.name} 里没有带时间轴的字幕，报告需要时间轴来分段。")
        others = [d.root.name for d in discover(ws.root.parent)
                  if d.root.name != ws.root.name and d.srt_files()]
        if others:
            print("  这些工作区有字幕：" + "、".join(others[:5])
                  + "\n  用法：python app.py report <上面对应的目录>")
        else:
            print("  先跑一次转写：python app.py run --video <视频> --out <工作区> --action transcribe")
        return 1

    llm = None if merged.report_offline else LLMClient(merged.llm())
    if llm is None:
        print("模式: 本地规则整理（未调用大模型）"
              + ("；如需调用模型请加 --online" if merged.api_model else ""))
    else:
        print(f"模型: {merged.api_model_effective()} @ {merged.api_base_effective()}  "
              f"(provider={merged.api_provider or '自动'} wire={merged.api_wire} "
              f"key={'已配置 ' + merged.api_key_hint() if merged.api_key_effective() else '空'})")
    print(f"画面: {merged.media_mode}（OCR 后端 {merged.ocr_engine}，每段最多 {merged.vision_frames} 张图）")

    try:
        result = generate_report(
            ws,
            engine=merged.report_engine,
            template_id=merged.report_template,
            export=merged.report_export,
            llm=llm,
            title=merged.title,
            # 工作区里没有截图时，报告阶段要自己抽帧：不把视频传下去就会拿到空路径
            video=str(merged.effective_video() or merged.video or ""),
            video_url=merged.video_url,
            chunk_sec=merged.report_chunk_sec,
            max_segments=merged.report_max_segments,
            max_chars_per_segment=merged.report_max_chars_per_segment,
            frames_per_segment=merged.report_frames_per_segment,
            max_tokens=merged.report_max_tokens,
            mode=merged.report_mode,
            workers=merged.report_workers,
            repair=merged.report_repair,
            pdf=merged.report_pdf,
            media_mode=merged.media_mode,
            ocr_engine=merged.ocr_engine,
            vision_frames=merged.vision_frames,
            ocr_max_chars=merged.ocr_max_chars,
            frame_dedupe=merged.frame_dedupe,
            frame_interval=merged.fixed_interval,
            scene_threshold=merged.scene_threshold,
            min_gap=merged.min_gap,
            scene_check_step=merged.scene_check_step,
            save_width=merged.save_width,
            jpeg_quality=merged.jpeg_quality,
            scene_detect=merged.enable_scene_detect,
            limit_seconds=merged.limit_seconds,
            report=_muted_progress(),
            delivery_plan=delivery_plan,
        )
    except PipelineError as exc:
        mark_status(merged, "error", error=str(exc))
        print(f"\n[失败] {exc}")
        return 1

    print()
    if delivery_plan:
        _print_deliveries(ws.root, result)
        if result.get("canceled"):
            return 130
        return 0 if result["validation"]["passed"] else 1
    if result.get("engine") == "structured":
        print(f"OK: {result['markdown']}\nOK: {result['json']}")
        return 0

    route = result.get("route_result") or {}
    validation = result.get("validation") or {}
    if validation.get("passed") is not False:
        print(f"OK: {result['target']}")
    export_label = _export_label(result)
    print(f"    模板={result['template_id']}（{result['template_name']}）"
          f"  导出={export_label}  {result['chars']} 字"
          f"  档位={result.get('profile', '')}／{result.get('mode', '')}")
    print(f"    路由：{route.get('video_type', '')} / {route.get('main_topic', '')}"
          f"  confidence={route.get('confidence', 0)}")
    if result.get("raw"):
        print(f"OK: {result['raw']}")
    for item in result.get("artifacts") or []:
        if item.get("kind") in ("tex", "pdf", "ipynb", "project"):
            extra = f"（{len(item.get('files') or [])} 个文件）" if item.get("kind") == "project" else ""
            print(f"OK: {item['path']}{extra}")
    if validation.get("report"):
        print(f"OK: {validation['report']}")
    print(f"校验：{'通过' if validation.get('passed') else '未通过'}"
          f"（{len(validation.get('errors') or [])} 错误 / {len(validation.get('warnings') or [])} 提示）")
    for err in (validation.get("errors") or [])[:6]:
        print(f"  ✗ {err}")
    if result.get("usage"):
        usage = result["usage"]
        print(f"用量: {usage.get('calls', 0)} 次调用 / "
              f"{usage.get('total_tokens', 0)} tokens / {usage.get('seconds', 0)}s")
    for warn in validation.get("warnings") or []:
        print(f"  ⚠ {warn}")

    if validation.get("passed") is False:
        reason = "；".join((validation.get("errors") or [])[:3])
        mark_status(merged, "error", error=f"报告校验未通过：{reason}")
        return 1
    return 0


EXPORT_LABELS = {
    "markdown": "Markdown",
    "tex": "LaTeX/PDF",
    "pdf": "PDF",
    "ipynb": "Notebook",
    "project": "工程树",
}


def _print_deliveries(root: Path, result: dict) -> None:
    for item in result.get("deliveries", []):
        print(f"  {item['audience_preset']}: {root / item['primary']}")
        for artifact in item["artifacts"]:
            if artifact["path"] != item["primary"] and artifact["kind"] != "figure":
                print(f"    {root / artifact['path']}")
        for warning in item["validation"]["warnings"]:
            print(f"    提示：{warning}")
    for item in result.get("delivery_attempts", []):
        if item["status"] != "published":
            print(f"  {item['audience_preset']} [{item['code']}] {item['error']}（run {item['run_id']}）")


def _export_label(result: dict) -> str:
    """把 export_type 翻译成用户能看懂的名字，并带上实际交付的文件。"""
    kind = str(result.get("export_type") or "markdown")
    files = [f for f in (result.get("deliverables") or []) if f]
    label = EXPORT_LABELS.get(kind, kind)
    if kind == "tex" and "lesson.pdf" not in files:
        label = "LaTeX（未编译 PDF）"
    return f"{label}（{' + '.join(files)}）" if files else label


def _build_run_parser(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("run", help="跑视频→教材流水线")
    p.add_argument("--video", "-v", type=str, default="", help="视频路径")
    p.add_argument("--out", "-o", type=str, default="", help="输出目录（相对项目根或绝对路径）")
    p.add_argument("--title", type=str, default="", help="教材标题")
    p.add_argument("--url", type=str, default="", help="来源链接，写进粗稿元信息")
    p.add_argument("--action", choices=ACTIONS, default="full", help="只跑某个阶段")
    p.add_argument("--whisper-model", type=str, default=None, choices=WHISPER_MODELS, help="Whisper 模型")
    p.add_argument("--device", type=str, default=None, choices=("auto", "cuda", "cpu"), help="运算设备")
    p.add_argument("--language", type=str, default=None, help="Whisper 语言，默认 Chinese")
    p.add_argument("--whisper-model-dir", type=str, default=None,
                   help="Whisper 权重目录，默认 <输出根>/models/whisper")
    p.add_argument("--fixed-interval", type=int, default=None, help="固定抽帧间隔（秒）")
    p.add_argument("--scene-threshold", type=float, default=None, help="场景变化阈值")
    p.add_argument("--min-gap", type=int, default=None, help="两帧最小间隔（秒）")
    p.add_argument("--scene-check-step", type=int, default=None, help="每 N 帧检测一次场景")
    p.add_argument("--save-width", type=int, default=None, help="保存图片最大宽度")
    p.add_argument("--jpeg-quality", type=int, default=None, help="JPEG 质量 1~100")
    p.add_argument("--window", type=int, default=None, help="粗稿时间窗（秒）")
    p.add_argument("--limit-seconds", type=float, default=None, help="只处理前 N 秒（调试用）")
    p.add_argument("--disable-scene-detect", action="store_true", help="只按固定间隔抽帧")
    p.add_argument("--skip-whisper", action="store_true", help="跳过转写，复用 --transcript")
    p.add_argument("--transcript", type=str, default=None, help="已有字幕 txt 路径")
    p.add_argument("--ffmpeg", type=str, default=None, help="ffmpeg 路径（默认自动探测）")
    # 报告 / 大模型
    p.add_argument("--template", type=str, default=None, choices=("auto",) + REPORT_TEMPLATE_IDS,
                   help="报告模板 ID（用 templates 查看内置和自定义模板）")
    p.add_argument("--engine", type=str, default=None, choices=("doc", "structured"),
                   help="报告引擎：doc 整篇生成 / structured 分段拼装")
    p.add_argument("--export", type=str, default=None, choices=REPORT_EXPORTS,
                   help="报告导出格式")
    p.add_argument("--audience", action="append", choices=("auto", *PRESET_IDS),
                   help="受众预设，可重复指定；auto 清除本次选择")
    p.add_argument("--no-pdf", action="store_true", help="本次不编译 PDF")
    p.add_argument("--api-base", type=str, default=None, help="OpenAI 兼容地址，如 https://api.deepseek.com/v1")
    p.add_argument("--api-key", type=str, default=None, help="API Key（也可用环境变量）")
    p.add_argument("--api-model", type=str, default=None, help="模型名")
    p.add_argument("--chunk-sec", type=int, default=None, help="素材分段：每段覆盖多少秒")
    p.add_argument("--max-segments", type=int, default=None, help="素材最多用多少段")
    p.add_argument("--report-workers", type=int, default=None, help="报告并发请求数（旧引擎）")
    p.add_argument("--offline-report", action="store_true", help="报告只做本地规则整理，不调用大模型")
    p.add_argument("--auto-report", action="store_true", help="「完整」流程末尾顺带生成报告")
    # 画面通道
    p.add_argument("--media", type=str, default=None, choices=("off", "ocr", "vision"),
                   help="图片怎么进报告：off 只按时间戳 / ocr 读画面文字 / vision 发图给多模态模型")
    p.add_argument("--ocr-engine", type=str, default=None,
                   choices=("auto", "windows", "rapidocr", "tesseract"), help="OCR 后端")
    p.add_argument("--vision-frames", type=int, default=None, help="每段最多发几张图")
    p.add_argument("--no-dedupe", action="store_true", help="关闭重复幻灯片去重")


def main(argv: list[str] | None = None) -> int:
    from . import __version__  # noqa: PLC0415

    parser = argparse.ArgumentParser(prog="videotb", description="视频 → 图文教材 + 固定格式报告（转写 / 抽帧 / 粗稿 / 报告）")
    parser.add_argument("--version", action="version", version=f"videotb {__version__}")
    sub = parser.add_subparsers(dest="command")

    _build_run_parser(sub)

    p_dl = sub.add_parser("download", help="只下载视频到本地（B站 / YouTube / 直链）")
    p_dl.add_argument("url", help="视频页面或直链")
    p_dl.add_argument("-o", "--out", default="", help="下载目录，默认 <输出根>/downloads")
    p_dl.add_argument("--cookies-browser", default="", help="chrome / edge / firefox（需登录的站点）")
    p_dl.add_argument("--max-height", type=int, default=0, help="只下这个高度以内，0 = 最佳画质")

    p_serve = sub.add_parser("serve", help="启动本地 Web UI")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8765)
    p_serve.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")

    p_list = sub.add_parser("list", help="列出工作区")
    p_list.add_argument("--root", default="", help="输出根目录，默认项目根")

    p_rough = sub.add_parser("rough", help="只重建粗稿")
    p_rough.add_argument("out", help="工作区目录")
    p_rough.add_argument("--window", type=int, default=120)
    p_rough.add_argument("--url", default="")

    p_rep = sub.add_parser("report", help="把工作区整理成讲义（素材包 → 路由 → 生成 → 校验）")
    p_rep.add_argument("out", help="工作区目录")
    p_rep.add_argument("--template", default=None, choices=("auto",) + REPORT_TEMPLATE_IDS,
                       help="强制指定模板；auto = 交给路由判断")
    p_rep.add_argument("--engine", default=None, choices=("doc", "structured"),
                       help="doc=整篇生成（默认）；structured=旧的分段拼装")
    p_rep.add_argument("--mode", default=None, choices=("paged", "doc"),
                       help="paged=逐页写解说再装配（默认）；doc=一次写整篇")
    p_rep.add_argument("--export", default=None, choices=REPORT_EXPORTS,
                       help="导出格式：tex 会交付 LaTeX/PDF（md 作为源文件保留）")
    p_rep.add_argument("--audience", action="append", choices=("auto", *PRESET_IDS),
                       help="受众预设，可重复指定；auto 清除本次选择")
    p_rep.add_argument("--retry-run", help="仅重试该失败场景，沿用当时的预设和证据")
    p_rep.add_argument("--wire", default=None, choices=("auto", "chat", "responses", "anthropic", "gemini"),
                       help="协议形状（参考 magpie）：auto 按 base_url 推断")
    p_rep.add_argument("--provider", default=None, help="服务 id（ollama/deepseek/anthropic/codex/opencode-go…）")
    p_rep.add_argument("--profile", default=None, choices=("auto", "tiny", "small", "medium", "large"),
                       help="模型档位：弱模型走分页，强模型整篇成文")
    p_rep.add_argument("--api-base", default=None)
    p_rep.add_argument("--api-key", default=None)
    p_rep.add_argument("--api-model", default=None)
    p_rep.add_argument("--chunk-sec", type=int, default=None, help="素材分段：每段覆盖多少秒")
    p_rep.add_argument("--max-segments", type=int, default=None, help="最多用多少段素材")
    p_rep.add_argument("--max-chars", type=int, default=None, help="每段送进模型的字数上限")
    p_rep.add_argument("--workers", type=int, default=None)
    p_rep.add_argument("--offline", action="store_true", help="不调用大模型，只做本地规则整理")
    p_rep.add_argument("--online", action="store_true", help="强制调用大模型（覆盖配置里的离线开关）")
    p_rep.add_argument("--media", default=None, choices=("off", "ocr", "vision"), help="图片怎么进报告")
    p_rep.add_argument("--ocr-engine", default=None, choices=("auto", "windows", "rapidocr", "tesseract"))
    p_rep.add_argument("--vision-frames", type=int, default=None, help="每段最多发几张图")
    p_rep.add_argument("--no-dedupe", action="store_true", help="关闭重复幻灯片去重")
    p_rep.add_argument("--no-repair", action="store_true", help="校验没过时不要让模型重修")
    p_rep.add_argument("--no-pdf", action="store_true", help="不编译 PDF（只出 md/tex）")

    p_tpl = sub.add_parser("templates", help="列出报告格式模板")

    args = parser.parse_args(argv)
    if getattr(args, "audience", None) is not None:
        try:
            args.audience = normalize_audience(args.audience)
        except PresetError as exc:
            parser.error(str(exc))
    cmd = args.command or "serve"

    if cmd == "templates":
        for item in list_templates():
            print(f"{item['id']:<24}{item['export_type']:<10}{item['name']:<14}{item['description']}")
        return 0

    if cmd == "download":
        return _cmd_download(args)

    if cmd == "report":
        return _cmd_report(args)

    if cmd == "serve":
        from .server.app import serve  # noqa: PLC0415 - 延迟导入，纯 CLI 用法不需要起服务

        return serve(host=getattr(args, "host", "127.0.0.1"), port=getattr(args, "port", 8765),
                     open_browser=not getattr(args, "no_browser", False))

    if cmd == "list":
        root = Path(args.root) if args.root else project_root()
        items = discover(root)
        if not items:
            print(f"没有找到工作区：{root}")
            return 0
        print(f"{'目录':<28}{'帧':>5}{'产物':>10}  更新")
        for ws in items:
            info = ws.info()
            print(f"{info['name'][:26]:<28}{info['frames']:>5}{len(info['markdown']):>10}  {info['updated_text']}")
        return 0

    if cmd == "rough":
        from .core.rough import build_rough  # noqa: PLC0415

        ws = Workspace(Path(args.out).resolve())
        srt = next(iter(ws.srt_files()), None)
        if srt is None:
            print("工作区里没有带时间轴的字幕（.srt/.vtt/.json）")
            return 1
        result = build_rough(ws.root, srt, window_sec=args.window, video_url=args.url)
        print(f"OK: {result['rough']}\nOK: {result['slides']}")
        return 0

    # ---------------------------------------------------------- run
    try:
        settings = load_settings()
    except PipelineError as exc:
        _print_config_error(exc)
        return 1
    overrides: dict = {}
    for field, value in {
        "video": args.video or None,
        "out": args.out or None,
        "title": args.title or None,
        "video_url": args.url or None,
        "whisper_model": args.whisper_model,
        "whisper_model_dir": args.whisper_model_dir,
        "device": args.device,
        "language": args.language,
        "fixed_interval": args.fixed_interval,
        "scene_threshold": args.scene_threshold,
        "min_gap": args.min_gap,
        "scene_check_step": args.scene_check_step,
        "save_width": args.save_width,
        "jpeg_quality": args.jpeg_quality,
        "window_sec": args.window,
        "limit_seconds": args.limit_seconds,
        "ffmpeg": args.ffmpeg,
        "skip_whisper": True if args.skip_whisper else None,
        "transcript": args.transcript,
        "enable_scene_detect": False if args.disable_scene_detect else None,
        "report_template": args.template,
        "audience_preset": args.audience,
        "report_engine": args.engine,
        "report_export": args.export,
        "report_pdf": False if args.no_pdf else None,
        "api_base": args.api_base,
        "api_key": args.api_key,
        "api_model": args.api_model,
        "report_chunk_sec": args.chunk_sec,
        "report_max_segments": args.max_segments,
        "report_workers": args.report_workers,
        "report_offline": True if args.offline_report else None,
        "auto_report": True if args.auto_report else None,
        "media_mode": args.media,
        "ocr_engine": args.ocr_engine,
        "vision_frames": args.vision_frames,
        "frame_dedupe": False if args.no_dedupe else None,
    }.items():
        if value is not None:
            overrides[field] = value

    # 只给了链接（没给 --video）：从链接开始，别用配置里残留的本地视频
    if args.url and not args.video:
        overrides["video"] = ""

    merged = Settings.from_dict({**settings.to_dict(), **overrides})
    try:
        delivery_plan = validate_report_config(merged, args.action, pdf_explicit=args.no_pdf)
    except PipelineError as exc:
        _print_config_error(exc)
        return 1
    saved = replace(merged, audience_preset=settings.audience_preset) if args.audience == [] else merged
    save_settings(saved)
    if args.action == "report" and not args.video:
        workspace = Workspace(merged.out_dir())
        merged.out = str(workspace.root)
        merged.video = workspace.manifest().get("video", merged.video)

    ff = merged.ffmpeg_path()
    print(f"ffmpeg: {ff or '未找到（转写/抽音频阶段会失败）'}")
    print(f"输出目录: {merged.out_dir()}")

    try:
        result = run_pipeline(merged, action=args.action, report=_muted_progress(), delivery_plan=delivery_plan)
    except PipelineError as exc:
        mark_status(merged, "error", error=str(exc))
        print(f"\n[失败] {exc}")
        return 1
    except KeyboardInterrupt:
        mark_status(merged, "canceled", error="用户中断")
        print("\n[中断]")
        return 130

    print()
    if result.get("report_skipped"):
        mark_status(merged, "error", error=f"报告阶段失败：{result['report_skipped']}")
        print(f"报告阶段失败：{result['report_skipped']}；转写/截图产物保留，退出码 2。")
        return 2
    report_result = result.get("report") or {}
    if delivery_plan:
        _print_deliveries(merged.out_dir(), report_result)
        if report_result.get("canceled"):
            return 130
    report_validation = report_result.get("validation") or {}
    if report_validation.get("passed") is False:
        reason = "；".join((report_validation.get("errors") or [])[:3])
        mark_status(merged, "error", error=f"报告校验未通过：{reason}")
        code = 2 if delivery_plan and args.action == "full" else 1
        print(f"报告校验未通过：{reason}；证据已发布，退出码 {code}。")
        return code
    print(f"完成：{result['name']}  ·  {result['frames']} 张截图  ·  用时 {result['elapsed']}s")
    for name in result["markdown"]:
        print(f"  Markdown: {(Path(result['path']) / name).name}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
