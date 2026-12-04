#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""接口功能测试：临时端口起一个真实服务实例，逐个打接口（不联网、不用 GPU）。

    python tools/api_test.py

不碰用户配置（配置读写重定向到 ``.videotb/dbg/api/``）、不占用 8765
（另起 ``127.0.0.1:0`` 随机端口），跑完自动清理临时工作区。
"""

from __future__ import annotations

import json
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

API = ROOT / ".videotb" / "dbg" / "api"
cfg.APP_DIR = API / "app"
cfg.CONFIG_FILE = cfg.APP_DIR / "config.json"
cfg.APP_DIR.mkdir(parents=True, exist_ok=True)

from videotb.server.app import build_server  # noqa: E402

SRC_WS = ROOT / "1-petal_20260517_101105-1080P 高清-AVC_output"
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
        test_browse_and_pick()
        test_workspace(ws)
        test_llm_and_ocr(ws)
        test_jobs(ws)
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
