#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""接口功能测试：临时端口起一个真实服务实例，逐个打接口（不联网、不用 GPU）。

    python tools/api_test.py

不碰用户配置（配置读写重定向到 ``.videotb/dbg/api/``）、不占用 8765
（另起 ``127.0.0.1:0`` 随机端口），跑完自动清理临时工作区。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from videotb import config as cfg  # noqa: E402

API = Path(os.environ.get("VIDEOTB_TEST_ROOT", ROOT / ".videotb" / "dbg")) / "api"
cfg.APP_DIR = API / "app"
cfg.CONFIG_FILE = cfg.APP_DIR / "config.json"
cfg.APP_DIR.mkdir(parents=True, exist_ok=True)

from videotb.server.app import build_server  # noqa: E402

from sample_fixture import create_sample

SRC_WS = create_sample(API / "synthetic_source")
WS_NAME = "api_ws"
stats = {"ok": 0, "fail": 0, "skip": 0}
failures: list[str] = []
BASE = ""


def check(name: str, ok: bool, detail: str = "") -> bool:
    print(f"  [{'OK  ' if ok else 'FAIL'}] {name}" + (f" ｜ {detail}" if detail else ""))
    if ok:
        stats["ok"] += 1
    else:
        stats["fail"] += 1
        failures.append(name)
    return bool(ok)


def skip(name: str, why: str) -> None:
    print(f"  [SKIP] {name} ｜ {why}")
    stats["skip"] += 1


def request(method: str, path: str, body: dict | None = None,
            timeout: int = 120) -> tuple[int, bytes, str]:
    url = BASE + path
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return res.status, res.read(), res.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(), exc.headers.get("Content-Type", "")


def get_json(path: str, timeout: int = 120) -> tuple[int, dict]:
    status, raw, _ = request("GET", path, timeout=timeout)
    try:
        return status, json.loads(raw.decode("utf-8", "ignore"))
    except json.JSONDecodeError:
        return status, {}


def post_json(path: str, body: dict | None = None, timeout: int = 300) -> tuple[int, dict]:
    status, raw, _ = request("POST", path, body or {}, timeout=timeout)
    try:
        return status, json.loads(raw.decode("utf-8", "ignore"))
    except json.JSONDecodeError:
        return status, {}


def seed_workspace() -> Path:
    ws = API / WS_NAME
    if ws.exists():
        shutil.rmtree(ws, ignore_errors=True)
    (ws / "transcript").mkdir(parents=True, exist_ok=True)
    (ws / "frames").mkdir(parents=True, exist_ok=True)
    srt = next(iter(sorted((SRC_WS / "transcript").glob("*.srt"))), None)
    if srt is None:
        raise SystemExit("缺少样本字幕")
    shutil.copy2(srt, ws / "transcript" / srt.name)
    txt = srt.with_suffix(".txt")
    if txt.exists():
        shutil.copy2(txt, ws / "transcript" / txt.name)
    for p in sorted((SRC_WS / "frames").glob("*.jpg"))[:4]:
        shutil.copy2(p, ws / "frames" / p.name)
    (ws / "materials.md").write_text("# 接口测试工作区\n\n正文\n", encoding="utf-8")
    return ws


def wait_job(job_id: str, timeout: float = 180) -> dict:
    """读 SSE 直到作业结束，返回最后一条状态。"""
    url = f"{BASE}/api/jobs/{job_id}/events?since=0"
    last: dict = {}
    seen_sse = False
    with urllib.request.urlopen(url, timeout=timeout) as res:
        for raw in res:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data: "):
                continue
            seen_sse = True
            data = json.loads(line[6:])
            if data.get("type") == "ping":
                continue
            if data.get("type") == "end":
                last = {"status": data.get("status"), "result": data.get("result") or {}}
                break
            last = data
    last["_sse"] = seen_sse
    return last


# ------------------------------------------------------------------ 用例

def test_basic() -> None:
    print("\n=== 基础接口 ===")
    status, body = get_json("/api/health")
    check("/api/health 200", status == 200 and body.get("ok") is True)
    check("health 报版本与工作区根", bool(body.get("version")) and bool(body.get("workspace_root")),
          str(body.get("version")))
    check("health 探测到 ffmpeg", bool(body.get("ffmpeg")), str(body.get("ffmpeg"))[-40:])

    status, body = get_json("/api/state")
    check("/api/state 200 且含工作区与配置",
          status == 200 and isinstance(body.get("workspaces"), list) and "settings" in body,
          f"{len(body.get('workspaces') or [])} 个工作区")
    check("state 里的密钥是掩码", body["settings"].get("api_key", "***") in ("***", ""),
          str(body["settings"].get("api_key")))

    status, raw, ctype = request("GET", "/")
    check("首页返回 HTML", status == 200 and "text/html" in ctype and b"videotb" in raw.lower(),
          f"{len(raw)}B")
    status, raw, ctype = request("GET", "/app.js")
    check("静态 JS 可取", status == 200 and b"function" in raw, f"{len(raw)}B")
    status, _, _ = request("GET", "/nope.css")
    check("不存在的静态资源 404", status == 404, str(status))
    status, _, _ = request("GET", "/api/does-not-exist")
    check("未知接口 404", status == 404, str(status))


def test_settings() -> None:
    print("\n=== 配置接口 ===")
    status, body = get_json("/api/settings")
    check("GET /api/settings", status == 200 and "settings" in body)
    status, saved = post_json("/api/settings", {"settings": {
        "api_base": "http://127.0.0.1:9/v1", "api_model": "tmp-model",
        "api_key": "sk-tmp-1234567890", "report_offline": True}})
    check("POST /api/settings 保存成功", status == 200 and saved.get("ok"), str(saved)[:60])
    hint = (saved.get("settings") or {}).get("api_key")
    check("保存后密钥只回掩码", hint == "***", str(hint))
    status, body = get_json("/api/settings")
    check("密钥已落盘（掩码不覆盖原值）",
          body["settings"].get("_api_key_hint", "").startswith("sk-t"),
          body["settings"].get("_api_key_hint", ""))
    status, saved2 = post_json("/api/settings", {"settings": {"api_key": "***"}})
    check("回传掩码不会清空密钥",
          (saved2.get("settings") or {}).get("_api_key_hint", "").startswith("sk-t"),
          (saved2.get("settings") or {}).get("_api_key_hint", ""))


def test_catalog() -> None:
    print("\n=== 模板 / 画面通道 / 探测 ===")
    status, body = get_json("/api/templates")
    ids = [t["id"] for t in body.get("templates") or []]
    check("/api/templates 返回模板清单", status == 200 and len(ids) >= 10, f"{len(ids)} 个")
    check("导出格式里没有 docx", "docx" not in (body.get("exports") or []),
          str([e for e in body.get("exports") or [] if "docx" in e]))
    check("预设清单非空", bool(body.get("presets")), f"{len(body.get('presets') or [])} 家")
    presets = body.get("audience_presets") or []
    check("受众预设目录独立于模型供应商",
          [(item["id"], item["version"]) for item in presets]
          == [("academic", "1.1"), ("dev", "1.0"), ("enterprise", "1.0"), ("creator", "1.0")]
          and all(item["allowed_exports"] for item in presets)
          and isinstance(body.get("current_audience_preset"), list))
    check("引擎/模式/档位齐全",
          bool(body.get("engines")) and bool(body.get("modes")) and bool(body.get("profiles")))

    status, body = get_json("/api/media")
    check("/api/media 返回画面通道", status == 200 and bool(body.get("modes")), str(body.get("current")))
    check("下载后端信息", bool((body.get("download") or {}).get("label")),
          str((body.get("download") or {}).get("label")))

    ws = API / WS_NAME
    test_video = ROOT / ".videotb" / "dbg" / "fn" / "media" / "test6s.mp4"
    status, body = post_json("/api/probe", {"video": str(test_video)})
    if test_video.exists():
        check("探测视频拿到时长", status == 200 and body.get("video", {}).get("duration", 0) > 0,
              f"{body.get('video', {}).get('duration')}s")
    else:
        skip("探测视频", "没有测试视频（先跑 tools/functional_test.py media 生成）")
    status, body = post_json("/api/probe", {"video": str(ws / "no_such.mp4")})
    check("探测不存在的视频给出人话错误",
          status != 200 or body.get("ok") is False, str(body.get("error"))[:40])


def test_custom_templates() -> None:
    print("\n=== 自定义输出模板 ===")
    status, original = get_json("/api/templates/lecture_document")
    check("内置模板可读取提示词以供复制", status == 200 and bool(original.get("template", {}).get("user_prompt")))
    draft = {"name": "期末复习讲义", "export_type": "markdown", "user_prompt": "写复习提纲",
             "system_prompt": "按课程要点组织内容", "required_sections": ["复习提纲"]}
    status, _ = post_json("/api/templates/lecture_document", draft)
    check("修改内置模板会被拒绝", status == 400, str(status))
    status, _ = post_json("/api/templates", dict(draft, export_type="invalid"))
    check("拒绝未知导出格式", status == 400, str(status))
    status, body = post_json("/api/templates", draft)
    template_id = body.get("template", {}).get("template_id", "")
    if not check("创建自定义模板并返回 ID", status == 201 and template_id.startswith("custom_"), str(status)):
        return
    path = f"/api/templates/{template_id}"
    try:
        status, details = get_json(path)
        check("读取模板保留提示词和章节", status == 200 and all(
            details.get("template", {}).get(key) == value for key, value in draft.items()))
        status, data = post_json(path, dict(draft, name="更新后的复习讲义"))
        check("修改模板保留原 ID", status == 200 and data.get("template", {}).get("template_id") == template_id)
        status, catalog = get_json("/api/templates")
        entry = next((item for item in catalog.get("templates", []) if item["id"] == template_id), {})
        check("模板清单回读更新后的名称", status == 200 and entry.get("name") == "更新后的复习讲义")
        req = urllib.request.Request(BASE + path, headers={"Origin": "https://example.org"})
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                origin_status = response.status
        except urllib.error.HTTPError as exc:
            origin_status = exc.code
        check("跨站页面不能读取自定义提示词", origin_status == 403)
    finally:
        status, _, _ = request("DELETE", path)
        check("删除自定义模板", status == 200)
    status, _ = get_json(path)
    check("删除后详情返回 404", status == 404)
    status, body = post_json(path, dict(draft, name="尝试恢复的模板"))
    check("更新已不存在的自定义模板返回 404", status == 404 and body.get("ok") is False, str(status))
    status, _ = get_json(path)
    check("失败的更新没有重新创建模板", status == 404, str(status))


def test_browse_and_pick() -> None:
    print("\n=== 目录浏览 / 原生对话框 ===")
    status, body = post_json("/api/browse", {})
    check("空路径返回常用位置", status == 200 and bool(body.get("suggest")),
          f"{len(body.get('suggest') or [])} 个建议")
    status, body = post_json("/api/browse", {"path": str(API)})
    names = [d["name"] for d in body.get("dirs") or []]
    check("列出子目录", status == 200 and WS_NAME in names, str(names[:4]))
    check("列出媒体文件（frames 里的 jpg 不算媒体）",
          isinstance(body.get("files"), list), f"{len(body.get('files') or [])} 个文件")
    status, body = post_json("/api/browse", {"path": str(API / "no_such_dir")})
    check("不存在的目录报错", body.get("ok") is False, str(body.get("error"))[:40])

    # /api/pick 会真弹 Windows 对话框：测试里换成快速 stub，
    # 否则无人值守环境下会弹窗/挂到超时（这一条本身就是为了证明「不会把线程挂死」）。
    import videotb.server.picker as picker_mod
    real_pick = picker_mod.pick
    picker_mod.pick = lambda kind="video", start="", timeout=None: {
        "ok": True, "path": str(API / "picked.mp4"), "kind": kind, "stubbed": True}
    try:
        status, body = post_json("/api/pick", {"kind": "video", "start": str(API)}, timeout=60)
        check("/api/pick 返回 JSON 且带路径",
              status == 200 and body.get("ok") is True and body.get("path"), str(body)[:60])
    finally:
        picker_mod.pick = real_pick

    script = picker_mod.build_script("video", str(API))
    check("选择框脚本带无桌面快速失败", "__NO_GUI__" in script and "UserInteractive" in script)


def test_workspace(ws: Path) -> None:
    print("\n=== 工作区接口 ===")
    status, body = get_json(f"/api/ws/{WS_NAME}/info")
    info = body.get("workspace") or {}
    check("info 有产物与清单", status == 200 and info.get("name") == WS_NAME
          and "artifacts" in info and "markdown_files" in info, f"{info.get('frames')} 帧")
    check("info 不再返回 docx 字段", "docx" not in info)
    check("info 和 manifest 含报告来源状态",
          info.get("report_stale") is False and "report_pack_id" in info
          and info.get("manifest", {}).get("report_stale") is False
          and "report_pack_id" in info.get("manifest", {}))

    status, body = get_json(f"/api/ws/{WS_NAME}/frames")
    frames = body.get("frames") or []
    check("frames 列出截图与时间", status == 200 and bool(frames),
          f"{len(frames)} 张 / {frames[0]['label'] if frames else ''}")
    check("frames 带可访问 URL", all("url" in f for f in frames))

    status, body = get_json(f"/api/ws/{WS_NAME}/md?name=materials.md")
    check("md 读取内容", status == 200 and "接口测试工作区" in (body.get("text") or ""),
          f"{body.get('size')}B")
    status, body = get_json(f"/api/ws/{WS_NAME}/md?name=no_such.md")
    check("md 不存在时 404", status == 404, str(status))

    status, body = get_json(f"/api/ws/{WS_NAME}/list/frames")
    items = body.get("items") or []
    check("list/frames 列出文件", status == 200 and bool(items), f"{len(items)} 个")

    if frames:
        status, raw, ctype = request("GET", frames[0]["url"].replace("/api", "/api", 1))
        check("file 接口能取到图片", status == 200 and len(raw) > 1000 and "image" in ctype,
              f"{len(raw)}B {ctype}")
    status, raw, headers = request("GET", f"/api/ws/{WS_NAME}/download/materials.md")
    check("download 返回附件", status == 200, str(status))

    status, raw, ctype = request("GET", f"/api/ws/{WS_NAME}/zip")
    check("zip 打包成功", status == 200 and raw[:2] == b"PK" and "zip" in ctype,
          f"{len(raw)}B")
    check("zip 里不含音频", b"audio/" not in raw, "含 audio/" if b"audio/" in raw else "干净")

    status, body = post_json(f"/api/ws/{WS_NAME}/docx", {"md": "materials.md"})
    check("DOCX 接口已下线", status == 404, str(status))

    status, *_ = request("GET", f"/api/ws/{WS_NAME}/file/../../../windows/win.ini")
    check("越界取文件被挡下", status in (403, 404), str(status))
    status, body = get_json("/api/ws/not_a_ws/info")
    check("不存在的工作区 404", status == 404, str(status))


def test_llm_and_ocr(ws: Path) -> None:
    print("\n=== 模型连通 / OCR 预览 ===")
    status, body = post_json("/api/llm/test", {"settings": {
        "api_base": "http://127.0.0.1:9/v1", "api_model": "dead-model",
        "api_key": "sk-x", "api_timeout": 5}}, timeout=120)
    check("连不上的模型如实报错", status == 200 and body.get("ok") is False,
          str(body.get("error"))[:60])

    frames = sorted((ws / "frames").glob("*.jpg"))
    if not frames:
        skip("OCR 预览", "工作区没有截图")
        return
    status, body = post_json("/api/ocr/preview", {"ws": WS_NAME, "frame": frames[0].name},
                             timeout=180)
    if status == 200 and not body.get("engine") and not (body.get("lines") or []):
        # 受限环境（无桌面 / 管道受限 / 未装 OCR 后端）里 Windows OCR 会静默返回空
        skip("OCR 预览（本机后端没给出文字）", str(body.get("error"))[:60] or "engine 为空")
    else:
        check("OCR 预览返回引擎与文本字段",
              status == 200 and {"engine", "text", "lines"} <= set(body),
              f"engine={body.get('engine')} 行数={len(body.get('lines') or [])}")
    status, body = post_json("/api/ocr/preview", {"ws": WS_NAME, "frame": "nope.jpg"})
    check("OCR 拿不存在的帧报错", status == 404 or body.get("ok") is False, str(status))


def test_jobs(ws: Path) -> None:
    print("\n=== 作业接口 ===")
    settings = {
        "out": str(ws), "media_mode": "off", "report_offline": True,
        "report_pdf": False, "auto_tune": True, "title": "接口测试",
    }
    status, body = post_json("/api/jobs", {"action": "materials", "settings": settings})
    job = body.get("job") or {}
    check("起作业", status == 200 and bool(job.get("id")), str(job.get("status")))
    if not job.get("id"):
        return

    status2, body2 = post_json("/api/jobs", {"action": "materials", "settings": settings})
    check("同靶标第二个作业被 409 挡住", status2 == 409, f"{status2} {str(body2.get('error'))[:30]}")

    events = wait_job(job["id"])
    check("SSE 有事件流", events.get("_sse") is True)
    check("作业成功结束", events.get("status") == "done", str(events.get("status")))
    result = events.get("result") or {}
    check("作业结果带回产物工作区名", result.get("name") == WS_NAME, str(result.get("name"))[:20])
    check("作业结果含阶段列表", bool(result.get("steps")), str(result.get("steps")))

    status, body = get_json(f"/api/jobs/{job['id']}?since=0")
    snap = body.get("job") or {}
    check("job 快照可查", status == 200 and snap.get("status") == "done",
          f"{len(snap.get('logs') or [])} 行日志")
    status, body = get_json(f"/api/jobs/{job['id']}?since=999")
    check("since 超范围时返回空增量", not (body.get("job") or {}).get("logs"))
    status, body = post_json(f"/api/jobs/{job['id']}/cancel")
    check("已结束作业取消返回 ok=false", status == 200 and body.get("ok") is False)
    status, body = get_json("/api/jobs/not-a-job")
    check("不存在的作业 404", status == 404, str(status))


def test_historical_report(ws: Path) -> None:
    from videotb.core.evidence import read_json
    from videotb.core.materials_package import build_package
    from videotb.core.publication import REPORT_CURRENT, REPORT_MIRROR
    from videotb.core.report import generate_report
    from videotb.core.workspace import Workspace

    workspace = Workspace(ws)
    generate_report(workspace, engine="structured", template_id="course", media_mode="off", pdf=False)
    report = read_json(ws / REPORT_CURRENT)
    frame = workspace.evidence_pack()["frames"][0]
    old_bytes = (ws / frame["asset_relpath"]).read_bytes()
    path = workspace.frames_dir / frame["compat_name"]
    path.write_bytes(old_bytes + b"new frame content")
    build_package(workspace, media_mode="off")
    (ws / REPORT_MIRROR).unlink()
    (ws / "report.md").unlink()
    base = f"/api/ws/{WS_NAME}"
    status, data = get_json(f"{base}/md?name=report.md&release={report['release_sha256']}")
    url = f"{base}/file/{frame['asset_relpath']}"
    check("历史报告预览解析冻结图片", status == 200 and url in data.get("text", ""))
    status, body, _ = request("GET", url)
    check("历史报告图片仍是旧字节", status == 200 and body == old_bytes)
    status, body, _ = request("GET", f"{base}/file/frames/{frame['compat_name']}")
    check("工作区帧入口仍指向当前截图", status == 200 and body != old_bytes)
    check("预览不回放镜像", not (ws / REPORT_MIRROR).exists())


def test_audience_jobs(ws: Path) -> None:
    print("\n=== 受众预设作业 ===")
    preferences = {"audience_preset": "dev", "report_template": "auto", "report_export": "auto"}
    status, stored = post_json("/api/settings", {"settings": preferences})
    check("配置保存单个预设为数组", status == 200 and stored.get("settings", {}).get("audience_preset") == ["dev"])
    status, invalid = post_json("/api/settings", {"settings": {"audience_preset": ["auto", "dev"]}})
    check("配置拒绝混合 auto 的受众", status == 400 and invalid.get("code") == "invalid_audience")
    status, catalog = get_json("/api/templates")
    check("模板目录返回已保存受众", status == 200 and catalog.get("current_audience_preset") == ["dev"])
    _, before = get_json("/api/jobs")
    out = ws.parent / "reject_audience_job"
    cases = [
        ({"audience_preset": "unknown"}, 400, "invalid_audience"),
        ({"audience_preset": "dev", "report_export": "html"}, 400, "unknown_export"),
        ({"audience_preset": "dev", "report_template": "custom_000000000000"}, 400, "unknown_template"),
        ({"audience_preset": ["academic", "dev"], "report_export": "tex"}, 422, "preset_conflict"),
        ({"audience_preset": "enterprise", "report_export": "pdf", "report_pdf": False}, 422, "preset_conflict"),
    ]
    for settings, expected_status, code in cases:
        status, error = post_json("/api/jobs", {"action": "full", "settings": {
            "auto_report": True, "out": str(out), "video": "", "video_url": "https://example.invalid/video.mp4",
            **settings,
        }})
        check(f"受众作业预检返回 {expected_status} {code}", status == expected_status and error.get("code") == code
              and bool(error.get("conflicts")) and bool(error.get("allowed")))
    _, after = get_json("/api/jobs")
    check("静态冲突没有创建作业或工作区", before == after and not out.exists())

    common = {"report_export": "markdown", "media_mode": "off", "report_offline": True,
              "report_pdf": False, "report_chunk_sec": 30}
    status, body = post_json("/api/jobs", {"action": "report", "ws": WS_NAME, "settings": {
        **common, "audience_preset": ["academic", "creator", "academic"],
    }})
    job = body.get("job") or {}
    params = job.get("params") or {}
    audience = ["academic", "creator"]
    check("作业固化有序受众和逐项计划", status == 200 and params.get("audience_preset") == audience
          and [item["template_id"] for item in params.get("delivery_plan", [])]
          == ["lecture_document", "general_markdown"])
    if job.get("id"):
        events = wait_job(job["id"])
        check("SSE 返回受众作业结果", events.get("status") == "done"
              and events.get("result", {}).get("report", {}).get("audience_preset") == audience)
        status, snap = get_json(f"/api/jobs/{job['id']}")
        check("轮询保留原作业预设计划", status == 200
              and snap.get("job", {}).get("params", {}).get("delivery_plan") == params.get("delivery_plan"))
        manifest = json.loads((ws / "manifest.json").read_text(encoding="utf-8"))
        check("工作区记录最近报告尝试的受众", manifest.get("audience_preset") == audience)
        check("两项场景均已发布", [item["status"] for item in manifest.get("delivery_attempts", [])]
              == ["published", "published"])

    status, body = post_json("/api/jobs", {"action": "report", "ws": WS_NAME, "settings": {
        **common, "audience_preset": ["creator"], "report_export": "bundle",
    }})
    check("显式知识包请求进入作业", status == 200)
    if status == 200:
        result = wait_job(body["job"]["id"])
        deliveries = result.get("result", {}).get("report", {}).get("deliveries", [])
        check("知识包场景发布", result.get("status") == "done" and len(deliveries) == 1)
        if deliveries:
            delivery = deliveries[0]
            path = f"/api/ws/{WS_NAME}/bundle?run_id={delivery['run_id']}"
            status, data, _ = request("GET", path + f"&revision={delivery['revision']}")
            check("从受管发布分块下载知识包", status == 200 and data.startswith(b"PK"))
            status, _, _ = request("GET", path + "&revision=999")
            check("错误修订无法下载知识包", status == 404)

    status, body = post_json("/api/jobs", {"action": "report", "ws": WS_NAME, "settings": {
        **common, "audience_preset": ["creator", "enterprise"], "report_export": "auto",
    }})
    if check("启动含独立场景的作业", status == 200):
        result = wait_job(body["job"]["id"])
        report = result.get("result", {}).get("report", {})
        attempts = report.get("delivery_attempts", [])
        if check("部分成功时任务显示失败，成功件仍可用", result.get("status") == "error"
                 and [item["status"] for item in attempts] == ["published", "failed"]):
            run_id = attempts[1]["run_id"]
            status, payload = post_json(f"/api/ws/{WS_NAME}/deliveries/{run_id}/retry",
                                        {"settings": {"audience_preset": ["dev"], "report_offline": True}})
            if check("重试锁定原失败场景和 run ID", status == 200
                     and payload["job"]["params"]["audience_preset"] == ["enterprise"]):
                again = wait_job(payload["job"]["id"])
                attempts = again.get("result", {}).get("report", {}).get("delivery_attempts", [])
                check("重试只执行该场景，证据仍不足时明确失败", again.get("status") == "error"
                      and [item["run_id"] for item in attempts] == [run_id])

    status, body = post_json("/api/jobs", {"action": "report", "ws": WS_NAME, "settings": common})
    job = body.get("job") or {}
    check("没有受众字段的旧请求沿用旧路由", status == 200 and job.get("params", {}).get("audience_preset") == [])
    if job.get("id"):
        events = wait_job(job["id"])
        check("旧请求重新生成成功", events.get("status") == "done")
    _, stored = get_json("/api/settings")
    check("旧请求保留已存的受众偏好", stored.get("settings", {}).get("audience_preset") == ["dev"])
    post_json("/api/settings", {"settings": {"audience_preset": []}})


def main() -> int:
    API.mkdir(parents=True, exist_ok=True)
    ws = seed_workspace()
    httpd, _api = build_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    global BASE
    BASE = f"http://127.0.0.1:{port}"
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05},
                     daemon=True).start()
    print(f"临时服务：{BASE}（工作区 {ws}）")
    try:
        # 把「输出根目录」指到调试目录，接口才能看见 api_ws（否则会去项目根下找）
        status, saved = post_json("/api/settings", {"settings": {"workspace_root": str(API)}})
        check("把输出根目录指到调试目录", status == 200 and saved.get("ok") is True, str(status))
        test_basic()
        test_settings()
        test_catalog()
        test_custom_templates()
        test_browse_and_pick()
        test_workspace(ws)
        test_llm_and_ocr(ws)
        test_jobs(ws)
        test_audience_jobs(ws)
        test_historical_report(ws)
        print("\n=== 删除工作区 ===")
        status, body = request("DELETE", f"/api/ws/{WS_NAME}")[:2]
        body_json = json.loads(body.decode("utf-8", "ignore") or "{}")
        check("DELETE 工作区", status == 200 and body_json.get("ok") is True, str(status))
        check("目录确实没了", not ws.exists())
    finally:
        httpd.shutdown()
        httpd.server_close()
        shutil.rmtree(ws, ignore_errors=True)

    print(f"\n通过 {stats['ok']} ／ 失败 {stats['fail']} ／ 跳过 {stats['skip']}")
    if failures:
        print("失败项：" + "、".join(failures[:12]))
    return 1 if stats["fail"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
