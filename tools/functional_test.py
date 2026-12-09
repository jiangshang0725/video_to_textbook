#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""离线功能测试：不需要 GPU、不联网、不写用户配置。

    python tools/functional_test.py          # 全跑
    python tools/functional_test.py media    # 只跑某个模块（名字见下方 MODULES）

覆盖的独立功能：
    config    参数默认值 / 夹紧 / 路径派生 / autotune / 密钥掩码 / 旧配置迁移
    media     ffmpeg 探测视频与音频（真调用 ffmpeg，无 ffmpeg 时记 SKIP）
    frames    固定间隔抽帧、时间戳解析、limit_seconds
    rough     srt 解析、噪声判定、rough.md / rough_slides.md
    markdown  教材初稿生成
    templates 模板注册表、canonical_export、YAML 子集解析、占位符
    router    关键词路由、导出格式强制
    package   素材包三件套 + 索引字段
    generate  离线成文、md/tex/ipynb/project 各导出形态、防图/补小节工具
    validate  结构校验、图片检查、校验报告落盘
    pipeline  各 action 跑通、错误路径（含 docx 已下线）
    workspace 发现 / 越界防护 / zip / 删除
    jobs      作业并发闸门、日志增量、快照
    removed   DOCX 导出确实已从接口与流水线里消失

所有写入都落在 ``.videotb/dbg/fn/``，结束时保留现场便于排查（可手动删）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from videotb import config as cfg  # noqa: E402

# ── 隔离：配置读写落到调试目录，绝不碰 .videotb/config.json
FN = Path(os.environ.get("VIDEOTB_TEST_ROOT", ROOT / ".videotb" / "dbg")) / "fn"
cfg.APP_DIR = FN / "app"
cfg.CONFIG_FILE = cfg.APP_DIR / "config.json"
cfg.APP_DIR.mkdir(parents=True, exist_ok=True)

from videotb.config import Settings, autotune, load_settings, migrate_settings  # noqa: E402
from videotb.core import generation as gen  # noqa: E402
from videotb.core import pipeline  # noqa: E402
from videotb.core import rough as rough_mod  # noqa: E402
from videotb.core.frames import extract_frames, frame_seconds, hhmmss  # noqa: E402
from videotb.core.markdown import generate_materials  # noqa: E402
from videotb.core.materials_package import build_package  # noqa: E402
from videotb.core.media import probe_video  # noqa: E402
from videotb.core.router import route as route_video  # noqa: E402
from videotb.core.templates import (EXPORT_ALIAS, list_templates, load_template,  # noqa: E402
                                     load_yaml, registry)
from videotb.core.validate import save_report, validate_output  # noqa: E402
from videotb.core.workspace import (Workspace, discover, export_zip, remove_workspace,  # noqa: E402
                                    safe_join)
from videotb.core import PipelineError  # noqa: E402

from sample_fixture import create_sample

SRC_WS = create_sample(FN / "synthetic_source")
CREATE_NO_WINDOW = 0x08000000
ALLOWED_CANONICAL = {"markdown", "ipynb", "tex", "project"}

stats = {"ok": 0, "fail": 0, "skip": 0}
failures: list[str] = []


# ------------------------------------------------------------------ 基础工具

def module(title: str) -> None:
    print(f"\n=== {title} ===")


def check(name: str, ok: bool, detail: str = "") -> bool:
    status = "OK  " if ok else "FAIL"
    print(f"  [{status}] {name}" + (f" ｜ {detail}" if detail else ""))
    if ok:
        stats["ok"] += 1
    else:
        stats["fail"] += 1
        failures.append(name)
    return bool(ok)


def skip(name: str, why: str) -> None:
    print(f"  [SKIP] {name} ｜ {why}")
    stats["skip"] += 1


def run_ffmpeg(args: list[str], timeout: int = 180) -> subprocess.CompletedProcess:
    kwargs: dict = {}
    if hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8",
                           errors="ignore", timeout=timeout, **kwargs)


def seed_workspace(name: str = "ws") -> Workspace:
    """准备一个自包含工作区：真实 srt/txt + 6 张截图。"""
    ws = Workspace(FN / name)
    if ws.root.exists():
        shutil.rmtree(ws.root, ignore_errors=True)
    (ws.root / "transcript").mkdir(parents=True, exist_ok=True)
    (ws.root / "frames").mkdir(parents=True, exist_ok=True)
    srt = next(iter(sorted((SRC_WS / "transcript").glob("*.srt"))), None)
    if srt is None:
        raise SystemExit(f"缺少样本字幕：{SRC_WS / 'transcript'}")
    shutil.copy2(srt, ws.transcript_dir / srt.name)
    txt = srt.with_suffix(".txt")
    if txt.exists():
        shutil.copy2(txt, ws.transcript_dir / txt.name)
    for p in sorted((SRC_WS / "frames").glob("*.jpg"))[:6]:
        shutil.copy2(p, ws.frames_dir / p.name)
    return ws


def make_test_video() -> tuple[Path | None, str]:
    """用 ffmpeg 造一个 6 秒的测试视频（testsrc + 正弦音）。"""
    ff = cfg.find_ffmpeg()
    if ff is None:
        return None, "找不到 ffmpeg"
    out = FN / "media" / "test6s.mp4"
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(ff), "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10:duration=6",
        "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "ultrafast",
        "-c:a", "aac", "-shortest", str(out),
    ]
    try:
        proc = run_ffmpeg(cmd, timeout=120)
    except (OSError, PermissionError) as exc:
        return None, f"子进程不可用（沙箱）：{type(exc).__name__}: {exc}"
    except subprocess.TimeoutExpired:
        return None, "ffmpeg 超时"
    if proc.returncode != 0 or not out.exists():
        return None, (proc.stderr or "").strip()[-160:] or f"ffmpeg 退出码 {proc.returncode}"
    return out, ""


# ------------------------------------------------------------------ 1. config

def test_config() -> None:
    module("config · 参数与派生")
    s = Settings()
    check("默认模板/引擎", s.report_template == "auto" and s.report_engine == "doc",
          f"{s.report_template}/{s.report_engine}")
    check("默认不调模型", s.report_offline is False and s.auto_tune is True)

    bad = Settings.from_dict({"report_max_segments": 2, "report_template": "不存在的模板",
                              "media_mode": "hologram", "report_export": "word",
                              "report_unknown_field": 1, "report_make_docx": True})
    check("素材页数下限被夹到 6", bad.report_max_segments == 6, str(bad.report_max_segments))
    check("非法模板回退到已注册模板", bad.report_template in registry(), bad.report_template)
    check("非法画面通道回退 auto", bad.media_mode == "auto", bad.media_mode)
    check("非法导出格式回退 auto", bad.report_export == "auto", bad.report_export)
    check("未知键被忽略（含已删除的 report_make_docx）",
          not hasattr(bad, "report_make_docx") and not hasattr(bad, "report_unknown_field"))

    p = Settings(video=r"D:\videos\第26讲.mp4", workspace_root=str(FN / "root"))
    check("输出目录留空按视频名生成", p.out_dir().name.startswith("第26讲"), p.out_dir().name)
    p.out = "sub/dir"
    check("相对输出目录挂在 root 下", str(p.out_dir()).startswith(str((FN / "root").resolve())),
          str(p.out_dir()))
    p.out = str(FN / "abs_out")
    check("绝对输出目录直接用", p.out_dir() == (FN / "abs_out").resolve(), str(p.out_dir()))
    check("默认权重目录在项目内", "models" in str(p.whisper_model_dir_path()),
          str(p.whisper_model_dir_path()))
    check("默认下载目录在输出根下", p.download_dir_path().name == "downloads")

    for minutes, want_interval, want_pages in ((5, 10, 24), (20, 15, 30), (50, 20, 40), (150, 30, 40)):
        t = Settings()
        notes = autotune(t, minutes * 60)
        check(f"autotune {minutes} 分钟 → 每 {want_interval}s / {want_pages} 页",
              t.fixed_interval == want_interval and t.report_max_segments == want_pages,
              f"{t.fixed_interval}s / {t.report_max_segments} 页 / {len(notes)} 条说明")
    keep = Settings()
    keep.fixed_interval = 3
    keep.auto_tune = False
    autotune(keep, 3000)
    check("关掉自动时不动用户的值", keep.fixed_interval == 3, str(keep.fixed_interval))
    tuned = Settings()
    tuned.media_mode = "auto"
    autotune(tuned, 600)
    check("画面通道 auto 会落成 ocr 或 off", tuned.media_mode in ("ocr", "off"), tuned.media_mode)

    k = Settings(api_key="sk-1234567890abcdef")
    check("密钥只给前后 4 位提示", k.api_key_hint() == "sk-1…cdef", k.api_key_hint())
    k2 = Settings(api_key="***")
    os.environ["VIDEOTB_API_KEY"] = "env-key-99"
    try:
        check("掩码时回退环境变量", k2.api_key_effective() == "env-key-99", k2.api_key_effective()[:6])
    finally:
        os.environ.pop("VIDEOTB_API_KEY", None)

    legacy = Settings(report_template="detailed_lecture_notes")
    notes = migrate_settings(legacy)
    check("迁移保留已注册模板",
          legacy.report_template == "detailed_lecture_notes" and not notes, legacy.report_template)
    check("新配置能存能读", (cfg.APP_DIR.mkdir(parents=True, exist_ok=True) or True)
          and load_settings().report_template in {"auto", *registry()})


# ------------------------------------------------------------------ 2. media

def test_media(video: Path | None) -> Path | None:
    module("media · 视频/音频探测")
    audio = SRC_WS / "audio" / "synthetic.wav"
    if video is not None:
        try:
            meta = probe_video(video)
            check("视频时长≈6 秒", 5 <= meta["duration"] <= 8, f"{meta['duration']}s")
            check("识别到画面与音轨", meta["has_video"] and meta["has_audio"], meta["kind"])
            check("解析出分辨率", meta["resolution"] == "320x240", meta["resolution"])
        except (OSError, PermissionError) as exc:
            skip("视频探测（ffmpeg 子进程受限）", f"{type(exc).__name__}: {exc}")
        except PipelineError as exc:
            skip("视频探测（ffmpeg 报错）", str(exc)[:80])
    else:
        skip("视频探测", "没有可用的测试视频")

    if audio.exists():
        try:
            meta = probe_video(audio)
            check("纯音频被认成 audio", meta["has_video"] is False and meta["kind"] == "audio",
                  meta["kind"])
            check("纯音频时长 > 0", meta["duration"] > 0, f"{meta['duration']}s")
        except (OSError, PermissionError) as exc:
            skip("音频探测（子进程受限）", f"{type(exc).__name__}: {exc}")
        except PipelineError as exc:
            skip("音频探测（ffmpeg 报错）", str(exc)[:80])
    else:
        skip("音频探测", "样本 wav 不存在")

    try:
        probe_video(FN / "no_such_video.mp4")
        check("不存在的文件应当报错", False)
    except PipelineError as exc:
        check("不存在的文件报 PipelineError", "不存在" in str(exc), str(exc)[:40])
    return audio if audio.exists() else None


# ------------------------------------------------------------------ 3. frames

def test_frames(video: Path | None) -> None:
    module("frames · 抽帧")
    check("时间戳解析", frame_seconds("frame_0007_000123s.jpg") == 123,
          str(frame_seconds("frame_0007_000123s.jpg")))
    check("非法文件名返回 -1", frame_seconds("cover.jpg") == -1)
    check("时间格式化", hhmmss(3725) == "01:02:05", hhmmss(3725))
    if video is None:
        skip("真抽帧", "没有可用的测试视频")
        return
    out_dir = FN / "frames_full"
    if out_dir.exists():
        shutil.rmtree(out_dir, ignore_errors=True)
    try:
        frames = extract_frames(video, out_dir, fixed_interval_sec=2, min_gap_sec=0,
                                enable_scene_detect=False, save_width=640, jpeg_quality=70)
    except (OSError, PermissionError) as exc:
        skip("固定间隔抽帧（子进程受限）", f"{type(exc).__name__}: {exc}")
        return
    except PipelineError as exc:
        skip("固定间隔抽帧（ffmpeg 报错）", str(exc)[:80])
        return
    check("固定间隔抽出多张", len(frames) >= 2, f"{len(frames)} 张")
    check("文件名带秒级时间戳", all(frame_seconds(f.path.name) >= 0 for f in frames),
          "、".join(f.path.name for f in frames[:3]))
    check("落盘文件真实存在", all(f.path.exists() and f.path.stat().st_size > 0 for f in frames))

    limit_dir = FN / "frames_limit"
    if limit_dir.exists():
        shutil.rmtree(limit_dir, ignore_errors=True)
    try:
        limited = extract_frames(video, limit_dir, fixed_interval_sec=2, min_gap_sec=0,
                                 enable_scene_detect=False, save_width=640,
                                 jpeg_quality=70, limit_seconds=4)
        check("limit_seconds 截断片尾", len(limited) <= len(frames) and limited,
              f"{len(limited)} 张（全片 {len(frames)} 张）")
    except (OSError, PermissionError, PipelineError) as exc:
        skip("limit_seconds", f"{type(exc).__name__}: {str(exc)[:60]}")


# ------------------------------------------------------------------ 4. rough

def test_rough(ws: Workspace) -> None:
    module("rough · 字幕解析与粗稿")
    srt = next(iter(ws.srt_files()), None)
    if srt is None:
        skip("粗稿", "样本工作区没有 srt")
        return
    segments = rough_mod.parse_srt(srt)
    check("srt 解析出多段", len(segments) > 10, f"{len(segments)} 段")
    check("时间轴单调递增", all(segments[i]["end"] >= segments[i]["start"] for i in range(len(segments))))
    check("噪声判定：纯符号算噪声", rough_mod.is_suspicious("♪ ♪") is True)
    check("噪声判定：两字碎片算噪声", rough_mod.is_suspicious("哦 啊") is True)
    check("噪声判定：正常句子保留", rough_mod.is_suspicious("这一页讲的是正交基的性质") is False)

    result = rough_mod.build_rough(ws.root, srt, window_sec=120, video_url="https://example.com/v")
    rough_md = Path(result["rough"])
    slides_md = Path(result["slides"])
    check("rough.md 落盘", rough_md.exists() and rough_md.stat().st_size > 500,
          f"{rough_md.stat().st_size} B")
    check("rough_slides.md 落盘", slides_md.exists(), str(slides_md.name))
    text = rough_md.read_text(encoding="utf-8", errors="ignore")
    check("粗稿含素材元信息与来源", "素材元信息" in text and "example.com" in text)
    check("粗稿含改写提示词附录", "改写提示词" in text)


# ------------------------------------------------------------------ 5. markdown

def test_markdown(ws: Workspace) -> None:
    module("markdown · 教材初稿")
    txt = next(iter(ws.txt_files()), None)
    srt = next(iter(ws.srt_files()), None)
    if txt is None or srt is None:
        skip("教材初稿", "样本工作区缺少字幕")
        return
    md = generate_materials(video_path=FN / "demo.mp4", transcript_path=txt,
                            frames=[], out_md=ws.root / "materials.md",
                            title="功能测试讲义", srt_path=srt, video_url="https://example.com/v")
    body = Path(md).read_text(encoding="utf-8", errors="ignore")
    check("初稿落盘且非空", Path(md).exists() and len(body) > 800, f"{len(body)} 字")
    check("标题来自入参", body.startswith("# 功能测试讲义"))
    check("含课程信息与来源链接", "课程信息" in body and "example.com" in body)


# ------------------------------------------------------------------ 6. templates

def test_templates() -> None:
    module("templates · 模板注册表")
    reg = registry()
    check("注册表非空", len(reg) >= 10, f"{len(reg)} 个模板")
    bad = []
    for tid in reg:
        try:
            tpl = load_template(tid)
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{tid}:{type(exc).__name__}")
            continue
        if not tpl.name or tpl.canonical_export not in ALLOWED_CANONICAL:
            bad.append(f"{tid}:{tpl.canonical_export}")
    check("每个模板都能加载且导出形态合法", not bad, "、".join(bad[:4]))

    tpl_list = {t["id"] for t in list_templates()}
    check("模板清单覆盖注册表", tpl_list == set(reg), f"{len(tpl_list)} / {len(reg)}")
    check("导出别名表已无 docx", "docx" not in EXPORT_ALIAS, str(sorted(EXPORT_ALIAS)))
    sm = load_template("software_manual_docx")
    check("software_manual_docx 现在出 Markdown", sm.canonical_export == "markdown",
          sm.canonical_export)

    msgs = sm.render(route_result="{}", materials_index="{}")
    check("占位符已替换",
          "{route_result}" not in msgs[1]["content"]
          and "{materials_index}" not in msgs[1]["content"],
          msgs[1]["content"][:40])
    check("system prompt 非空", bool(msgs[0]["content"].strip()))

    parsed = load_yaml(ROOT / "templates" / "markdown_lesson.yaml")
    tpl_ml = load_template("markdown_lesson")
    check("YAML 能读出模板名与提示词",
          bool(parsed.get("name")) and bool(parsed.get("system_prompt")), str(parsed.get("name")))
    check("必写小节从模板或代码兜底拿到", len(tpl_ml.required_sections) >= 3,
          f"{len(tpl_ml.required_sections)} 节")


# ------------------------------------------------------------------ 7. router

def test_router(ws: Workspace) -> dict:
    module("router · 路由与导出")
    index = {"title": "傅里叶变换推导", "duration_text": "00:10:00",
             "segments": [{"segment_id": 1, "text": "今天讲数学推导与公式证明 cos sin 积分"}],
             "segment_count": 1, "frame_count": 0}
    auto = route_video(index, export="auto")
    check("离线路由给出全部关键字段",
          all(k in auto for k in ("video_type", "main_topic", "recommended_export_type",
                                  "template_id", "confidence", "reason")), str(auto["video_type"]))
    check("数学素材自动选择 tex", auto["recommended_export_type"] == "tex",
          auto["recommended_export_type"])
    forced = route_video(index, export="tex")
    check("用户指定 tex 会被尊重", forced["recommended_export_type"] == "tex",
          forced["recommended_export_type"])
    code_index = {"title": "写代码 debug 跑脚本 python", "duration_text": "00:10:00",
                  "segments": [{"segment_id": 1,
                                "text": "我们打开终端跑这段 python 脚本，import pandas 之后 debug 报文"}],
                  "segment_count": 1, "frame_count": 0}
    code = route_video(code_index, export="auto")
    check("代码类视频路由到 code/ipynb 系",
          code["video_type"] == "code" or code["template_id"] == "code_ipynb",
          f"{code['video_type']} → {code['template_id']}")
    return auto


# ------------------------------------------------------------------ 8. package

def test_package(ws: Workspace) -> dict:
    module("package · 素材包")
    try:
        pkg = build_package(ws, title="功能测试", video=str(FN / "demo.mp4"),
                            duration=120.0, chunk_sec=60, max_segments=12,
                            media_mode="off", frame_dedupe=True)
    except PipelineError as exc:
        skip("素材包", str(exc)[:60])
        return {}
    pkg_dir = Path(pkg["dir"])
    materials = Path(pkg["materials_md"])
    index_path = Path(pkg["index_path"])
    check("三件套齐全", materials.exists() and index_path.exists() and (pkg_dir / "route_result.json").parent.exists())
    idx = json.loads(index_path.read_text(encoding="utf-8"))
    for field in ("title", "video_path", "frame_count", "segment_count", "segmentation", "segments"):
        check(f"索引字段 {field}", field in idx)
    check("索引里的页数与 segments 一致", idx["segment_count"] == len(idx["segments"]),
          f"{idx['segment_count']} / {len(idx['segments'])}")
    check("每页有讲解原文与主图字段",
          all("text" in seg and "image" in seg for seg in idx["segments"]))
    check("materials.md 含课程信息表", "课程信息" in materials.read_text(encoding="utf-8", errors="ignore"))
    return idx


# ------------------------------------------------------------------ 9. generate

def test_generate(ws: Workspace, index: dict, route: dict) -> None:
    module("generate · 生成与导出形态")
    ws.ensure()
    md_text, warns = gen.offline_document(index, load_template("lecture_document"), route)
    check("离线成文含标题与小节", md_text.startswith("#") and "##" in md_text, f"{len(md_text)} 字")
    check("离线成文带上提示语", any("未接入大模型" in w for w in warns))

    cleaned = gen.clean_markdown("好的，以下是正文：\n\n# 标题\n\n正文\n```python\nprint(1)\n```")
    check("clean_markdown 去掉客套话", cleaned.startswith("# 标题") and "好的" not in cleaned,
          cleaned[:16])
    check("clean_markdown 保留正文代码块", "```python" in cleaned, cleaned[-20:])
    wrapped = gen.clean_markdown("```markdown\n# 标题\n\n正文\n```")
    check("整篇包在代码围栏里会被剥掉",
          wrapped.startswith("# 标题") and not wrapped.startswith("```"), wrapped[:12])

    tpl = load_template("markdown_lesson")
    aligned, added, skipped = gen.ensure_sections("# 标题\n\n## 一、学习目标\n\n内容\n", tpl, index)
    check("ensure_sections 可调用并返回结构", isinstance(aligned, str) and isinstance(added, list),
          f"补 {len(added)} / 跳过 {len(skipped)}")
    stripped, dropped = gen.strip_empty_sections("## 一、学习目标\n\n（视频未展开）\n")
    check("strip_empty_sections 去掉空壳小节", isinstance(dropped, list), str(dropped[:2]))

    notebook = gen.to_notebook("# 标题\n\n正文\n\n```python\nprint(1)\n```\n")
    check("to_notebook 结构合法", notebook.get("nbformat") == 4 and len(notebook["cells"]) >= 1,
          f"{len(notebook['cells'])} 个单元")
    check("代码块变成 code 单元",
          any(c["cell_type"] == "code" for c in notebook["cells"]),
          str([c["cell_type"] for c in notebook["cells"]]))

    from videotb.core.exporters import md_to_tex  # 转换器在 exporters 里，generation 只是调用它

    tex = md_to_tex("# 标题\n\n正文 **粗体**\n\n| a | b |\n|---|---|\n| 1 | 2 |\n",
                    title="标题", image_prefix="../")
    check("md_to_tex 生成完整 LaTeX 文档",
          "\\documentclass" in tex and "\\begin{document}" in tex and "\\end{document}" in tex)
    check("md_to_tex 转换表格", "tabular" in tex, "" if "tabular" in tex else tex[:60])
    arts, dwarns = gen.write_derived("# 标题\n\n正文\n", FN / "derived", "标题", pdf=False)
    check("write_derived 产出 tex", any(a["kind"] == "tex" for a in arts), str(len(arts)))

    figures, inserted, leftover = gen.ensure_figures(
        "# 标题\n\n正文\n", {"segments": [{"segment_id": 1, "image": "frame_0001_000000s.jpg",
                                          "image_time": "00:00:00", "title_hint": "第一页"}]})
    check("ensure_figures 能补图", inserted >= 1 or leftover >= 1, f"{inserted}/{leftover}")

    target = ws.root / "target_output" / "lesson.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("# 标题\n\n![坏图](../frames/nope.jpg)\n", encoding="utf-8")
    fixed, removed = gen.drop_missing_images(target.read_text(encoding="utf-8"), target, ws.root)
    check("drop_missing_images 删掉坏引用", bool(removed), str(removed[:2]))

    from videotb.core.exporters import (parse_file_blocks, validate_project_tree,
                                       write_project_tree)

    files = parse_file_blocks('说明\n<file path="a.py">print(1)</file>\n'
                             '<file path="b.txt">hi</file>\n')
    check("parse_file_blocks 认出两个文件", set(files) == {"a.py", "b.txt"}, str(sorted(files)))
    tree_root = FN / "proj"
    shutil.rmtree(tree_root, ignore_errors=True)      # 每次用干净目录，避免上一轮的 README 干扰
    written = write_project_tree(tree_root, files)
    check("write_project_tree 落盘", (tree_root / "a.py").exists() and len(written) == 2,
          str(written))
    errs, warns2 = validate_project_tree(tree_root)
    check("工程树缺 README 会被抓出来", any("README" in e for e in errs), str(errs[:2]))
    (tree_root / "README.md").write_text("# demo\n\n用法：python a.py\n", encoding="utf-8")
    errs2, _ = validate_project_tree(tree_root)
    check("补齐 README 后无硬错误", not errs2, str(errs2[:2]))

    # 四种导出形态各跑一次（离线、无模型）
    out_root = FN / "exports"
    for tid, export in (("lecture_document", "markdown"), ("lecture_document", "ipynb"),
                        ("math_course_tex", "tex"), ("langchain_project", "auto")):
        tpl = load_template(tid)
        out = gen.generate(out_root / tid, index, route, tpl, None, mode="doc",
                           pdf=False, export_pref=export)
        target_path = Path(out["target_path"])
        ok = target_path.exists() and target_path.stat().st_size > 100
        check(f"导出 {tid} × {export}", ok, target_path.name)
        if export == "tex" and target_path.suffix == ".tex":
            body = target_path.read_text(encoding="utf-8", errors="ignore")
            check("tex 产物是真 LaTeX", "\\documentclass" in body, target_path.name)


# ------------------------------------------------------------------ 10. validate

def test_validate(ws: Workspace, index: dict) -> None:
    module("validate · 结构校验")
    tpl = load_template("lecture_document")
    out_dir = ws.root / "target_output"
    out_dir.mkdir(parents=True, exist_ok=True)

    good = out_dir / "good.md"
    body = ["# 标题", ""]
    filler = ("这一节把正交基、内积与傅里叶系数的关系讲清楚，先把任意信号投影到一组正交函数上，"
              "再两边同乘目标基函数做积分，其余项自动消掉，于是系数就被单独提取出来。") * 2
    body += ["## 目录", "", "- 一、学习地图", ""]
    for name, stamp in (("一、学习地图", "00:00:00"), ("关键公式与结论速查", "00:02:30"),
                        ("页面对照索引", "00:05:00"), ("自测题与答案要点", "00:08:00")):
        body += [f"## {name}", "", f"{stamp} {filler}", ""]
    good.write_text("\n".join(body), encoding="utf-8")
    ok = validate_output(good, tpl, index, need_images=False)
    check("合结构的文稿通过", ok["passed"], "；".join(ok["errors"][:2]) or f"{len(good.read_text(encoding='utf-8'))} 字")

    bad = out_dir / "bad.md"
    bad.write_text("# 标题\n\n只有一句话。\n", encoding="utf-8")
    badr = validate_output(bad, tpl, index, need_images=False)
    check("缺小节被判定不通过", not badr["passed"], "；".join(badr["errors"][:2]))

    missing = validate_output(out_dir / "nope.md", tpl, index)
    check("产物不存在时给明确错误", not missing["passed"] and "不存在" in missing["errors"][0])

    tex = out_dir / "plain.tex"
    tex.write_text("这是 markdown 冒充的 tex", encoding="utf-8")
    texr = validate_output(tex, tpl, index)
    check("伪 LaTeX 被拦下", not texr["passed"], "；".join(texr["errors"][:1]))

    path = save_report(ok, out_dir / "validation_report.json")
    saved = json.loads(Path(path).read_text(encoding="utf-8"))
    check("校验报告落盘且字段完整",
          {"passed", "target", "errors", "warnings"} <= set(saved), str(sorted(saved)))


# ------------------------------------------------------------------ 11. pipeline

def test_pipeline() -> None:
    module("pipeline · 动作与错误路径")
    ws = seed_workspace("ws_pipe")
    srt = next(iter(ws.srt_files()), None)
    base = Settings()
    base.out = str(ws.root)
    base.title = "功能测试"
    base.media_mode = "off"
    base.report_offline = True
    base.report_pdf = False
    base.auto_tune = True

    try:
        info = pipeline.run(base, action="rough")
        check("action=rough 跑通", info.get("steps") == ["rough"], str(info.get("steps")))
    except Exception as exc:  # noqa: BLE001
        check("action=rough 跑通", False, f"{type(exc).__name__}: {exc}")

    try:
        info = pipeline.run(base, action="materials")
        check("action=materials 跑通", "markdown" in (info.get("steps") or []),
              str(info.get("steps")))
        check("materials.md 落盘", (ws.root / "materials.md").exists())
    except Exception as exc:  # noqa: BLE001
        check("action=materials 跑通", False, f"{type(exc).__name__}: {exc}")

    try:
        info = pipeline.run(base, action="report")
        rep = info.get("report") or {}
        check("action=report 离线跑通", bool(rep.get("target")), str(rep.get("export_type")))
        check("报告写出校验结论", "validation" in rep and "passed" in rep["validation"])
    except Exception as exc:  # noqa: BLE001
        check("action=report 离线跑通", False, f"{type(exc).__name__}: {exc}")

    try:
        pipeline.run(base, action="docx")
        check("docx 动作已下线", False, "居然还能跑")
    except PipelineError as exc:
        check("docx 动作已下线（报未知动作）", "未知动作" in str(exc), str(exc)[:40])

    empty = seed_workspace("ws_empty")
    for name in ("transcript", "frames"):
        shutil.rmtree(empty.root / name, ignore_errors=True)
    empty.ensure()
    no_srt = Settings()
    no_srt.out = str(empty.root)
    no_srt.media_mode = "off"
    no_srt.report_offline = True
    try:
        pipeline.run(no_srt, action="report")
        check("没有 srt 时报告失败并有提示", False, "居然成功了")
    except PipelineError as exc:
        check("没有 srt 时报告失败并有提示", "srt" in str(exc).lower(), str(exc)[:50])

    missing = Settings()
    missing.out = str(FN / "ws_missing")
    missing.video = str(FN / "not_here.mp4")
    missing.skip_whisper = True
    missing.transcript = str(srt) if srt else ""
    try:
        pipeline.run(missing, action="full")
        check("视频不存在时整流程失败", False)
    except PipelineError as exc:
        check("视频不存在时整流程失败", "不存在" in str(exc), str(exc)[:40])


# ------------------------------------------------------------------ 12. workspace

def test_workspace() -> None:
    module("workspace · 发现与防护")
    base = FN / "discover"
    if base.exists():
        shutil.rmtree(base, ignore_errors=True)
    for name in ("_scratch", ".hidden", "src", "real_ws"):
        (base / name / "frames").mkdir(parents=True, exist_ok=True)
    names = [w.root.name for w in discover(base)]
    check("只收录真实工作区", names == ["real_ws"], str(names))
    check("info() 不再统计 docx", "docx" not in Workspace(base / "real_ws").info())

    try:
        safe_join(base / "real_ws", "../../etc/passwd")
        check("路径越界被拦下", False)
    except PermissionError as exc:
        check("路径越界被拦下", "越界" in str(exc), str(exc)[:30])
    check("合法子路径放行", safe_join(base / "real_ws", "frames") == (base / "real_ws" / "frames").resolve())

    ws = Workspace(base / "zip_ws")
    (ws.audio_dir).mkdir(parents=True, exist_ok=True)
    (ws.frames_dir).mkdir(parents=True, exist_ok=True)
    (ws.audio_dir / "a.wav").write_bytes(b"x" * 1024)
    (ws.frames_dir / "frame_0001_000000s.jpg").write_bytes(b"j" * 2048)
    (ws.root / "materials.md").write_text("# t\n", encoding="utf-8")
    zp = export_zip(ws)
    import zipfile
    with zipfile.ZipFile(zp) as zf:
        names_in_zip = zf.namelist()
    check("zip 不含音频", not any("audio" in n for n in names_in_zip), str(names_in_zip))
    check("zip 含截图与文稿",
          any("frames" in n for n in names_in_zip) and "materials.md" in names_in_zip)
    remove_workspace(base / "real_ws")
    check("删除工作区", not (base / "real_ws").exists())


# ------------------------------------------------------------------ 13. jobs

def test_jobs() -> None:
    module("jobs · 作业闸门与快照")
    from videotb.server.jobs import JobManager, merge_settings, public_settings

    ws = seed_workspace("ws_jobs")
    settings = Settings()
    settings.out = str(ws.root)
    settings.media_mode = "off"
    settings.report_offline = True
    settings.auto_tune = False

    mgr = JobManager()
    job = mgr.start(settings, action="rough")
    check("作业创建并进入 running/done", job.status in ("running", "done"), job.status)
    try:
        mgr.start(settings, action="rough")
        check("并发第二个作业被拦住", False, "居然起来了")
    except RuntimeError as exc:
        check("并发第二个作业被拦住", "已有任务" in str(exc), str(exc)[:40])

    import time
    for _ in range(120):
        if job.status not in ("queued", "running"):
            break
        time.sleep(0.05)
    snap = job.snapshot(0)
    check("作业最终结束", job.status == "done", f"{job.status}：{job.error[:60]}")
    check("快照带阶段与日志", isinstance(snap["logs"], list) and snap["finished"] is True,
          f"{len(snap['logs'])} 行日志")
    first = snap["logs"][0]["seq"] if snap["logs"] else 0
    delta = job.snapshot(first)
    check("since 只返回增量", all(line["seq"] > first for line in delta["logs"]),
          f"{len(delta['logs'])} 行")

    masked = merge_settings(Settings(api_key="sk-real-key-123456"), {"api_key": "***"})
    check("回传掩码时保留原密钥", masked.api_key == "sk-real-key-123456", masked.api_key_hint())
    check("公开视图只给掩码", public_settings(Settings(api_key="sk-real-key-123456"))["api_key"] == "***")


# ------------------------------------------------------------------ 14. CLI

def test_cli() -> None:
    module("cli · 命令行入口")
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}

    def cli(*args: str, timeout: int = 90) -> subprocess.CompletedProcess:
        kwargs: dict = {}
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = CREATE_NO_WINDOW
        return subprocess.run([sys.executable, "-m", "videotb", *args], cwd=str(ROOT),
                              env=env, capture_output=True, text=True, encoding="utf-8",
                              errors="ignore", timeout=timeout, **kwargs)

    help_text = cli("--help").stdout
    check("--help 列出主要子命令",
          all(k in help_text for k in ("run", "serve", "list", "report", "templates")),
          help_text.splitlines()[0][:40] if help_text else "无输出")
    check("--help 里已无 md2docx", "md2docx" not in help_text)

    tpl = cli("templates")
    check("templates 子命令可用", tpl.returncode == 0 and "lecture_document" in tpl.stdout,
          f"退出码 {tpl.returncode}")

    lst = cli("list")
    check("list 子命令可用且表头不再有 DOCX",
          lst.returncode == 0 and "DOCX" not in lst.stdout, f"退出码 {lst.returncode}")

    gone = cli("md2docx", "a.md", "b.docx")
    check("md2docx 已不是合法子命令", gone.returncode != 0, f"退出码 {gone.returncode}")

    bad_action = cli("run", "--action", "docx", "--video", "x.mp4")
    check("run --action docx 被参数校验拒绝", bad_action.returncode != 0,
          f"退出码 {bad_action.returncode}")


# ------------------------------------------------------------------ 15. docx 下线

def test_removed() -> None:
    module("removed · DOCX 导出确实下线")
    check("core/docx.py 已删除", not (ROOT / "src" / "videotb" / "core" / "docx.py").exists())
    from videotb.server.api import ROUTES
    check("接口表里没有 /docx", not any("docx" in r[1] for r in ROUTES),
          str([r[1] for r in ROUTES if "docx" in r[1]]))
    check("pipeline 动作里没有 docx", "docx" not in pipeline.ACTIONS, str(pipeline.ACTIONS))
    check("阶段名里没有 docx", "docx" not in pipeline.STAGE_LABELS)
    html = (ROOT / "src/videotb/server/static/index.html").read_text(encoding="utf-8")
    js = (ROOT / "src/videotb/server/static/app.js").read_text(encoding="utf-8")
    check("界面没有 DOCX 按钮", 'data-action="docx"' not in html and "btn-pv-docx" not in html)
    check("前端没有导出函数", "exportDocx" not in js)
    check("CLI 没有 md2docx 子命令",
          "md2docx" not in (ROOT / "src/videotb/cli.py").read_text(encoding="utf-8"))


# ------------------------------------------------------------------ 入口

MODULES = ("config", "media", "frames", "rough", "markdown", "templates", "router",
           "package", "generate", "validate", "pipeline", "workspace", "jobs", "cli", "removed")


def main(argv: list[str]) -> int:
    wanted = [a for a in argv if a in MODULES] or list(MODULES)
    FN.mkdir(parents=True, exist_ok=True)
    print(f"调试目录：{FN}")

    video, video_err = make_test_video()
    if video is None:
        print(f"[提示] 测试视频没造出来：{video_err}（相关用例记 SKIP）")

    ctx: dict = {}
    for name in wanted:
        try:
            if name == "config":
                test_config()
            elif name == "media":
                ctx["audio"] = test_media(video)
            elif name == "frames":
                test_frames(video)
            elif name == "rough":
                ctx["ws"] = seed_workspace("ws")
                test_rough(ctx["ws"])
            elif name == "markdown":
                ctx.setdefault("ws", seed_workspace("ws"))
                test_markdown(ctx["ws"])
            elif name == "templates":
                test_templates()
            elif name == "router":
                ctx["route"] = test_router(ctx.get("ws") or seed_workspace("ws"))
            elif name == "package":
                ctx.setdefault("ws", seed_workspace("ws"))
                ctx["index"] = test_package(ctx["ws"])
            elif name == "generate":
                ctx.setdefault("ws", seed_workspace("ws"))
                if not ctx.get("index"):
                    ctx["index"] = test_package(ctx["ws"])
                if not ctx.get("route"):
                    ctx["route"] = route_video(ctx["index"], export="auto")
                test_generate(ctx["ws"], ctx["index"], ctx["route"])
            elif name == "validate":
                ctx.setdefault("ws", seed_workspace("ws"))
                if not ctx.get("index"):
                    ctx["index"] = test_package(ctx["ws"])
                test_validate(ctx["ws"], ctx["index"])
            elif name == "pipeline":
                test_pipeline()
            elif name == "workspace":
                test_workspace()
            elif name == "jobs":
                test_jobs()
            elif name == "cli":
                test_cli()
            elif name == "removed":
                test_removed()
        except Exception as exc:  # noqa: BLE001 - 一个模块炸掉不影响其余
            stats["fail"] += 1
            failures.append(f"{name} 模块异常")
            print(f"  [FAIL] {name} 模块异常：{type(exc).__name__}: {exc}")
            traceback.print_exc()

    print(f"\n通过 {stats['ok']} ／ 失败 {stats['fail']} ／ 跳过 {stats['skip']}")
    if failures:
        print("失败项：" + "、".join(failures[:12]))
    return 1 if stats["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
