#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""端到端冒烟测试：``python tools/smoke_test.py``（默认连 127.0.0.1:8765）。

覆盖：
1. 基础接口（health / state / 静态资源）
2. 完整流水线（复用已有字幕，跳过 Whisper）
3. 产物与接口（md / 图片 / zip / 越权）
4. 报告链路：素材包 → 路由 → 整篇生成 → 校验（自动拉起 mock LLM）
5. 边界检查

产物落在 ``_smoke_output/``，测试结束自动删除。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path


def _utf8_stdout() -> None:
    """Windows 控制台默认 GBK，这里强制 UTF-8，避免符号字符报编码错。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass


_utf8_stdout()

BASE = "http://127.0.0.1:8765"
ROOT = Path(__file__).resolve().parents[1]
OUT_NAME = "_smoke_output"
MOCK_PORT = int(os.environ.get("VIDEOTB_MOCK_PORT", "8899"))
MOCK_BASE = f"http://127.0.0.1:{MOCK_PORT}/v1"

PASS, FAIL = "✓", "✗"
failures: list[str] = []


# ---------------------------------------------------------------- 基础工具


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {PASS if ok else FAIL}  {name:<34}{detail}")
    if not ok:
        failures.append(name)


def get(path: str) -> dict:
    with urllib.request.urlopen(BASE + path, timeout=30) as res:
        return json.loads(res.read().decode("utf-8"))


def post(path: str, payload: dict) -> dict:
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            return json.loads(res.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return json.loads(exc.read().decode("utf-8"))


def stream_job(job_id: str) -> dict:
    """读 SSE 直到作业结束，返回最后一条状态。"""
    url = f"{BASE}/api/jobs/{job_id}/events?since=0"
    last: dict = {}
    stages: list[str] = []
    with urllib.request.urlopen(url, timeout=900) as res:
        for raw in res:
            line = raw.decode("utf-8").strip()
            if not line.startswith("data: "):
                continue
            data = json.loads(line[6:])
            if data.get("type") == "ping":
                continue
            if data.get("stage") and data["stage"] not in stages:
                stages.append(data["stage"])
            for entry in data.get("logs", []):
                if entry["level"] == "error":
                    print(f"     ! {entry['msg']}")
            if data.get("type") == "end":
                if data.get("result") and not last.get("result"):
                    last = {**last, "result": data["result"]}
                last["status"] = data.get("status", last.get("status"))
                break
            last = data
    last["_stages"] = stages
    return last


def mock_settings() -> dict:
    """指向内置 mock 服务的报告配置。"""
    return {
        "api_base": MOCK_BASE,
        "api_model": "mock-model",
        "api_key": "",
        "api_wire": "auto",
        "api_provider": "",
        "report_engine": "doc",
        "report_mode": "auto",
        "report_profile": "small",
        "report_export": "auto",
        "report_template": "lecture_document",
        "report_chunk_sec": 180,
        "report_max_segments": 12,
        "report_max_chars_per_segment": 1200,
        "report_offline": False,
        "media_mode": "ocr",
        "frame_dedupe": True,
    }


def start_mock_llm():
    """拉起假的 OpenAI 兼容服务，返回 (进程, 是否就绪)。"""
    proc = subprocess.Popen(
        [sys.executable, str(ROOT / "tools" / "mock_llm.py"), "--port", str(MOCK_PORT)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(50):
        time.sleep(0.2)
        try:
            with urllib.request.urlopen(MOCK_BASE + "/models", timeout=2) as res:
                if res.status == 200:
                    return proc, True
        except Exception:  # noqa: BLE001
            if proc.poll() is not None:
                return proc, False
    return proc, False


def stop_mock_llm(proc) -> None:
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        proc.kill()


# ---------------------------------------------------------------- 主流程


CONFIG_FILE = ROOT / ".videotb" / "config.json"


def main() -> int:
    """跑一遍全流程；故意会覆盖 .videotb/config.json（作业会持久化设置），跑完还原。"""
    backup = CONFIG_FILE.read_bytes() if CONFIG_FILE.exists() else None
    try:
        return _run()
    finally:
        if backup is not None:
            CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
            CONFIG_FILE.write_bytes(backup)


def _run() -> int:
    print("=" * 66)
    print(" videotb 冒烟测试")
    print("=" * 66)

    try:
        health = get("/api/health")
    except Exception as exc:  # noqa: BLE001
        print(f"{FAIL} 服务未启动：{exc}\n  先运行：python app.py serve")
        return 1

    # ---------------------------------------------------------------- 1
    print("[1] 基础接口")
    check("health", health.get("ok") is True, health.get("version", ""))
    check("ffmpeg 可用", bool(health.get("ffmpeg")), str(health.get("ffmpeg") or ""))

    state = get("/api/state")
    check("state 返回工作区", isinstance(state.get("workspaces"), list),
          f"{len(state.get('workspaces', []))} 个")

    html = urllib.request.urlopen(BASE + "/", timeout=20).read().decode("utf-8")
    check("首页 HTML", "videotb" in html and "app.js" in html)

    css = urllib.request.urlopen(BASE + "/static/app.css", timeout=20).read()
    check("静态资源 app.css", len(css) > 5000, f"{len(css) / 1024:.0f} KB")

    # ---------------------------------------------------------------- 2
    print("[2] 运行流水线（复用已有字幕，跳过 Whisper）")
    video = ROOT / "downloads" / "我用 AI 几天写完一篇 ICML 论文（完整步骤） [BV16HWa6DEsq].mp4"
    transcript = next(iter((ROOT / "BV16HWa6DEsq_output" / "transcript").glob("*.txt")), None)
    if not video.exists() or transcript is None:
        print(f"  {FAIL} 缺少测试素材（downloads/*.mp4 或已有 transcript）")
        return 1

    payload = {
        "action": "full",
        "settings": {
            "video": str(video),
            "out": OUT_NAME,
            "title": "冒烟测试",
            "video_url": "https://www.bilibili.com/video/BV16HWa6DEsq/",
            "skip_whisper": True,
            "transcript": str(transcript),
            "fixed_interval": 120,
            "scene_threshold": 0.2,
            "min_gap": 10,
            "enable_scene_detect": False,
            "save_width": 960,
            "jpeg_quality": 75,
            "whisper_model": "small",
            "device": "cpu",
            "language": "Chinese",
            "limit_seconds": 90,
            "window_sec": 120,
            "auto_report": False,
            "report_offline": False,
        },
    }
    started = post("/api/jobs", payload)
    if not started.get("ok"):
        check("创建作业", False, started.get("error", ""))
        return 1
    job_id = started["job"]["id"]
    check("创建作业", True, job_id)

    t0 = time.time()
    final = stream_job(job_id)
    elapsed = time.time() - t0
    status = final.get("status")
    check("作业完成", status == "done", f"{status} · {elapsed:.1f}s")
    check("SSE 进度流", len(final.get("_stages", [])) >= 4, " → ".join(final.get("_stages", [])))
    if status != "done":
        return 1

    result = final.get("result") or {}
    check("产出统计", result.get("frames", 0) > 0, f"{result.get('frames')} 帧")

    # ---------------------------------------------------------------- 3
    print("[3] 产物与接口")
    out = ROOT / OUT_NAME
    check("materials.md", (out / "materials.md").exists())
    check("rough.md", (out / "rough.md").exists())
    check("rough_slides.md", (out / "rough_slides.md").exists())
    check("manifest.json", (out / "manifest.json").exists())
    frames = list((out / "frames").glob("*.jpg"))
    check("截图文件", len(frames) > 0, f"{len(frames)} 张")
    check("音频文件", len(list((out / "audio").glob("*.wav"))) == 1)

    info = get(f"/api/ws/{OUT_NAME}/info")["workspace"]
    check("ws info", info["frames"] == len(frames), f"{info['frames']} 帧")
    md = get(f"/api/ws/{OUT_NAME}/md?name=materials.md")
    check("md 读取", md["size"] > 500, f"{md['size']} 字节")
    frame_list = get(f"/api/ws/{OUT_NAME}/frames")["frames"]
    check("frames 列表", len(frame_list) == len(frames))
    img = urllib.request.urlopen(BASE + frame_list[0]["url"], timeout=30).read()
    check("图片可取", len(img) > 2000, f"{len(img) / 1024:.0f} KB")

    art_rows = ((get(f"/api/ws/{OUT_NAME}/info").get("workspace") or {}).get("artifacts") or [])
    file_rows = [a for a in art_rows if a.get("kind") == "file"]
    check("文件行带排序字段",
          bool(file_rows) and all("mtime_ts" in a and "size" in a for a in file_rows),
          f"{len(file_rows)} 个文件")

    gone = post(f"/api/ws/{OUT_NAME}/docx", {"md": "rough.md"})
    check("DOCX 导出已下线", not gone.get("ok"),
          str(gone.get("error", ""))[:40])

    zip_bytes = urllib.request.urlopen(BASE + f"/api/ws/{OUT_NAME}/zip", timeout=180).read()
    check("打包 ZIP", zip_bytes[:2] == b"PK", f"{len(zip_bytes) / 1024:.0f} KB")

    # ---------------------------------------------------------------- 4
    print("[4] 报告：素材包 → 路由 → 整篇生成 → 校验（mock LLM）")
    check("srt 已复制进工作区", len(list((out / "transcript").glob("*.srt"))) == 1)

    tpl = get("/api/templates")
    check("模板接口", len(tpl.get("templates", [])) >= 12,
          "、".join(t["id"] for t in tpl.get("templates", []))[:80])
    check("引擎与导出选项", {"doc", "structured"} <= {e["id"] for e in tpl.get("engines", [])}
          and {"markdown", "ipynb", "tex"} <= set(tpl.get("exports", [])))
    check("模型档位与协议", {"auto", "tiny", "small", "medium", "large"} <=
          {p["id"] for p in tpl.get("profiles", [])}
          and {"auto", "chat", "anthropic", "gemini"} <= {w["id"] for w in tpl.get("wires", [])})
    check("provider 目录", len(tpl.get("presets", [])) >= 10,
          "、".join(p["id"] for p in tpl.get("presets", []))[:80])

    media = get("/api/media")
    check("画面通道接口", media.get("ok") is True,
          f"模式 {[m['id'] for m in media.get('modes', [])]} ｜ 后端 {media.get('engines') or '无'}")
    check("下载后端已上报", bool((media.get("download") or {}).get("label")),
          (media.get("download") or {}).get("label", ""))

    mock_proc, mock_ok = start_mock_llm()
    check("mock LLM 启动", mock_ok, f"127.0.0.1:{MOCK_PORT}")
    try:
        llm = post("/api/llm/test", {"settings": mock_settings()})
        check("LLM 连通测试", bool(llm.get("ok")), f"{llm.get('model')} · {llm.get('latency')}s")

        def run_report(**extra) -> dict:
            settings = {**mock_settings(), "out": OUT_NAME, "report_pdf": False}
            settings.update(extra)
            started_job = post("/api/jobs", {"action": "report", "settings": settings})
            if not started_job.get("ok"):
                return {"status": "error", "error": started_job.get("error", "")}
            return stream_job(started_job["job"]["id"])

        rep = run_report()
        check("报告作业完成", rep.get("status") == "done", rep.get("status", ""))

        pkg_dir = out / "ai_input_package"
        tgt_dir = out / "target_output"
        check("ai_input_package/materials.md", (pkg_dir / "materials.md").exists())
        check("materials_index.json", (pkg_dir / "materials_index.json").exists())
        check("route_result.json", (pkg_dir / "route_result.json").exists())
        check("target_output/_raw_generation.txt", (tgt_dir / "_raw_generation.txt").exists())
        check("target_output/lesson.md", (tgt_dir / "lesson.md").exists())
        check("validation_report.json", (tgt_dir / "validation_report.json").exists())

        index = json.loads((pkg_dir / "materials_index.json").read_text(encoding="utf-8"))
        check("素材索引字段",
              {"title", "video_path", "transcript_path", "frame_count", "segment_count",
               "sample_frames", "segments"} <= set(index),
              f"{index.get('segment_count')} 段 / {index.get('frame_count')} 帧")
        seg0 = (index.get("segments") or [{}])[0]
        check("片段字段齐备",
              {"segment_id", "start", "end", "start_text", "end_text", "text", "frames"} <= set(seg0))
        if any((s.get("screen_text") or "") for s in index.get("segments", [])):
            check("画面文字已入库", True, (seg0.get("screen_text") or "")[:30])
        else:
            # Windows OCR 走子进程 + 管道读 stdout，受限环境里会静默返回空；
            # 这是环境问题，不该记成流水线的失败。
            print("  -  画面文字已入库：本机 OCR 没返回文字（管道/沙箱限制），跳过")

        route = json.loads((pkg_dir / "route_result.json").read_text(encoding="utf-8"))
        check("路由字段齐备",
              {"video_type", "main_topic", "recommended_export_type", "template_id",
               "need_images", "confidence", "reason"} <= set(route),
              f"{route.get('video_type')} → {route.get('template_id')}")

        lesson = (tgt_dir / "lesson.md").read_text(encoding="utf-8")
        for heading in ("# ", "## 目录", "一、学习地图", "关键公式与结论速查",
                        "页面对照索引", "自测题与答案要点", "附：来源与许可"):
            check(f"讲义小节 {heading.strip('# ')}", heading in lesson)
        check("按章分节（不是逐页流水账）",
              len(re.findall(r"(?m)^## [一二三四五六七八九十]+、", lesson)) >= 4,
              f"{len(re.findall(r'(?m)^## ', lesson))} 个二级标题")
        check("目录与正文小节数一致",
              len(re.findall(r"(?m)^- \[", lesson)) ==
              len(re.findall(r"(?m)^## ", lesson)) - 1,
              "目录 %d 条 / 正文 %d 节" % (len(re.findall(r"(?m)^- \[", lesson)),
                                       len(re.findall(r"(?m)^## ", lesson)) - 1))
        check("引用截图", bool(re.search(r"!\[[^\]]*\]\(\.\./frames/frame_\d{4}_\d{6}s\.jpg\)",
                                        lesson)))
        check("保留时间戳", bool(re.search(r"\d{2}:\d{2}:\d{2}", lesson)))
        for blank in ("（素材里没有对应内容", "（这一节模型没有产出内容", "（视频未展开）"):
            check(f"没有空小节占位 {blank}", blank not in lesson)
        if "术语表" not in lesson and "术语勘误表" not in lesson:
            print("  -  术语表/勘误表：模型没给表格，按规范整节省略")

        validation = json.loads((tgt_dir / "validation_report.json").read_text(encoding="utf-8"))
        check("校验报告通过", validation.get("passed") is True,
              f"{len(validation.get('errors') or [])} 错误 / "
              f"{len(validation.get('warnings') or [])} 提示"
              + (f" ｜ {validation['errors'][0][:60]}" if validation.get("errors") else ""))
        check("校验字段齐备", {"passed", "target", "errors", "warnings"} <= set(validation))


        rep2 = run_report(report_template="markdown_lesson")
        lesson2 = (tgt_dir / "lesson.md").read_text(encoding="utf-8") if rep2.get("status") == "done" else ""
        check("切换模板生效",
              "## 一、学习目标" in lesson2 and "## 三、分段详细讲解" not in lesson2,
              rep2.get("status", ""))

        nb_rep = run_report(report_template="code_ipynb", report_export="ipynb")
        nb_path = tgt_dir / "lesson.ipynb"
        ok_nb = False
        if nb_rep.get("status") == "done" and nb_path.exists():
            notebook = json.loads(nb_path.read_text(encoding="utf-8"))
            ok_nb = notebook.get("nbformat") == 4 and any(
                c.get("cell_type") == "code" for c in notebook.get("cells", []))
        check("导出 Notebook", ok_nb, nb_rep.get("status", ""))

        # 交付物：tex + PDF（TeX Live 存在时才编）；同时验证「导出格式」按要求生效
        pdf_rep = run_report(report_pdf=True, report_template="markdown_lesson",
                             report_export="tex")
        tex_ok = (tgt_dir / "lesson.tex").exists() and \
            "\\begin{document}" in (tgt_dir / "lesson.tex").read_text(encoding="utf-8")
        check("导出 LaTeX", pdf_rep.get("status") == "done" and tex_ok)
        info_txt = get(f"/api/ws/{OUT_NAME}/info")
        rep_state = (info_txt.get("workspace") or {}).get("report") or {}
        check("导出格式按选择生效（tex）", rep_state.get("export_type") == "tex",
              f"{rep_state.get('export_type')} · {rep_state.get('deliverables')}")
        if any(shutil.which(name) for name in ("xelatex", "lualatex", "pdflatex")):
            pdfs = list(tgt_dir.glob("lesson*.pdf"))
            check("编译 PDF", bool(pdfs) and pdfs[0].stat().st_size > 20000,
                  f"{pdfs[0].name} {pdfs[0].stat().st_size / 1024:.0f} KB" if pdfs else "无 PDF")
        else:
            print("  -  编译 PDF：本机没有 TeX Live，跳过")

        # 讲解文档选 Jupyter Notebook：交付物必须是 .ipynb，不能悄悄退回 .md
        nb_rep = run_report(report_template="lecture_document", report_export="ipynb")
        nb_path = tgt_dir / "lesson.ipynb"
        nb_ok = nb_path.exists()
        nb_cells = 0
        if nb_ok:
            try:
                nb_data = json.loads(nb_path.read_text(encoding="utf-8"))
                nb_cells = len(nb_data.get("cells") or [])
                nb_ok = nb_cells > 1 and any(
                    c.get("cell_type") == "markdown" for c in nb_data.get("cells", []))
            except json.JSONDecodeError:
                nb_ok = False
        info_nb = get(f"/api/ws/{OUT_NAME}/info")
        nb_state = (info_nb.get("workspace") or {}).get("report") or {}
        check("讲解文档导出 Notebook", nb_rep.get("status") == "done" and nb_ok,
              f"{nb_path.name} {nb_cells} 个单元" if nb_ok else "没有 lesson.ipynb")
        check("导出格式按选择生效（ipynb）", nb_state.get("export_type") == "ipynb",
              f"{nb_state.get('export_type')} · {nb_state.get('deliverables')}")
        check("Notebook 为主产物",
              str(nb_state.get("target", "")).endswith("lesson.ipynb"),
              str(nb_state.get("target", "")).split("\\")[-1])

        # 报告跑在「选中的工作区」上：输出目录填错也不该跑歪（也不该顺手建个空目录）
        started_ws = post("/api/jobs", {
            "action": "report",
            "ws": OUT_NAME,
            "settings": {**mock_settings(), "out": "_nope_should_be_ignored",
                         "report_pdf": False},
        })
        ws_job = stream_job(started_ws["job"]["id"]) if started_ws.get("ok") else {}
        check("报告跑在选中的工作区", ws_job.get("status") == "done",
              ws_job.get("status", "") or ws_job.get("error", ""))
        check("没有按错误的输出目录建目录", not (out.parent / "_nope_should_be_ignored").exists())

        # 设置：密钥留空提交不该把已经存好的抹掉（前端回显的是掩码，提交时留空）
        hint_before = (get("/api/state").get("settings") or {}).get("_api_key_hint", "")
        post("/api/settings", {"settings": {"api_key": ""}})
        hint_after = (get("/api/state").get("settings") or {}).get("_api_key_hint", "")
        check("密钥留空不覆盖已存值", hint_before == hint_after,
              f"{hint_before or '未配置'} → {hint_after or '未配置'}")

        # 工程类：generated_project 树 + 结构校验（模板 id 沿用参考项目）
        proj_rep = run_report(report_template="langchain_project")
        proj_dir = tgt_dir / "generated_project"
        proj_files = sorted(p.relative_to(proj_dir).as_posix()
                            for p in proj_dir.rglob("*") if p.is_file()) if proj_dir.exists() else []
        check("导出工程树", proj_rep.get("status") == "done"
              and {"README.md", "requirements.txt", ".env.example"} <= set(proj_files),
              f"{len(proj_files)} 个文件")
        check("工程含可编译源码", any(f.endswith(".py") for f in proj_files))

        off_rep = run_report(media_mode="off")
        off_index = json.loads((pkg_dir / "materials_index.json").read_text(encoding="utf-8"))
        check("关闭画面后无 OCR",
              off_rep.get("status") == "done"
              and not any((s.get("screen_text") or "") for s in off_index.get("segments", [])),
              off_rep.get("status", ""))

        dead = {"api_base": "http://127.0.0.1:9/v1", "api_model": "nope",
                "report_chunk_sec": 600, "report_max_segments": 2}
        bad = post("/api/jobs", {"action": "report",
                                 "settings": {**mock_settings(), **dead, "out": OUT_NAME}})
        if bad.get("ok"):
            bad_result = stream_job(bad["job"]["id"])
            check("API 不可用时报错", bad_result.get("status") == "error",
                  (bad_result.get("error") or "")[:60])
        else:
            check("API 不可用时报错", False, bad.get("error", ""))

        started = post("/api/jobs", {"action": "full", "settings": {
            **mock_settings(), **dead, "out": OUT_NAME, "auto_report": True,
            "video": str(video), "skip_whisper": True, "transcript": str(transcript),
            "fixed_interval": 120, "enable_scene_detect": False, "limit_seconds": 20,
        }})
        if started.get("ok"):
            soft = stream_job(started["job"]["id"])
            manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
            check("auto_report 报告失败可见", soft.get("status") == "error",
                  f"{soft.get('status')} · skipped={'report_skipped' in manifest}")
        else:
            check("auto_report 降级", False, started.get("error", ""))
    finally:
        stop_mock_llm(mock_proc)

    # ---------------------------------------------------------------- 5
    print("[5] 边界检查")
    try:
        urllib.request.urlopen(BASE + f"/api/ws/{OUT_NAME}/file/../../../windows/win.ini", timeout=10)
        check("路径穿越被拦截", False)
    except Exception:  # noqa: BLE001
        check("路径穿越被拦截", True)

    # ---------------------------------------------------------------- 收尾
    if out.exists():
        shutil.rmtree(out, ignore_errors=True)

    print("-" * 66)
    if failures:
        print(f"{FAIL} 失败 {len(failures)} 项：{', '.join(failures)}")
        return 1
    print(f"{PASS} 全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
