# -*- coding: utf-8 -*-
"""本地 HTTP API。只用标准库，不引入 fastapi/uvicorn。

路由（前缀 /api）：
    GET    /health
    GET    /state                工作区列表 + 配置 + 运行中的作业
    GET    /settings
    POST   /settings             保存配置
    POST   /probe                探测视频（时长/分辨率）
    POST   /browse               浏览目录（选视频用）
    POST   /jobs                 新建作业
    GET    /jobs                 最近作业
    GET    /jobs/{id}            作业快照（since 参数取增量日志）
    GET    /jobs/{id}/events     SSE 日志流
    POST   /jobs/{id}/cancel     取消
    GET    /ws/{name}/info
    GET    /ws/{name}/frames
    GET    /ws/{name}/md         读取 Markdown 原文
    GET    /ws/{name}/file/{p}   取文件（图片/预览）
    GET    /ws/{name}/download/{p}
    GET    /ws/{name}/list/{sub}  列目录
    GET    /ws/{name}/zip        打包下载（不含音频）
    DELETE /ws/{name}            删除工作区
"""

from __future__ import annotations

import json
import mimetypes
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, unquote

from ..config import (API_PRESETS, AUDIO_SUFFIXES, MEDIA_SUFFIXES, VIDEO_SUFFIXES,
                      Settings, load_settings, project_root, save_settings)
from ..core import PipelineError
from ..core.media import probe_video
from ..core.workspace import (Workspace, discover, export_zip, human_size,
                              remove_workspace, safe_join)
from .jobs import JobManager, merge_settings, public_settings

JSON = "application/json; charset=utf-8"


@dataclass
class Response:
    status: int = 200
    body: bytes = b""
    content_type: str = JSON
    headers: dict[str, str] = field(default_factory=dict)
    stream: Callable[["Any"], None] | None = None

    def to_json(self) -> bytes:
        return self.body or json.dumps({}, ensure_ascii=False).encode()


def json_response(payload: Any, status: int = 200) -> Response:
    return Response(status=status, body=json.dumps(payload, ensure_ascii=False).encode("utf-8"))


def error_response(message: str, status: int = 400) -> Response:
    return json_response({"ok": False, "error": message}, status)


def file_response(path: Path, *, download: bool = False, content_type: str | None = None) -> Response:
    if not path.exists() or not path.is_file():
        return error_response(f"文件不存在：{path.name}", 404)
    ctype = content_type or mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    if path.suffix.lower() in (".md", ".txt", ".json", ".srt", ".vtt", ".tsv"):
        ctype = "text/plain; charset=utf-8"
    headers = {"Cache-Control": "no-cache"}
    if download:
        headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(path.name)}"
    return Response(status=200, body=path.read_bytes(), content_type=ctype, headers=headers)


class Api:
    def __init__(self, root: Path | None = None) -> None:
        self.root = root or project_root()
        self.jobs = JobManager()

    # ---------------------------------------------------------------- helpers
    def settings(self) -> Settings:
        return load_settings()

    def workspace(self, name: str) -> Workspace:
        ws_root = self.settings().workspace_root_path()
        safe = safe_join(ws_root, name)
        if not safe.is_dir():
            raise FileNotFoundError(f"工作区不存在：{name}")
        return Workspace(safe)

    # ---------------------------------------------------------------- 基础
    def health(self, ctx) -> Response:
        from .. import __version__  # noqa: PLC0415

        s = self.settings()
        ff = s.ffmpeg_path()
        return json_response({
            "ok": True,
            "version": __version__,
            "root": str(self.root),
            "ffmpeg": str(ff) if ff else None,
            "workspace_root": str(s.workspace_root_path()),
            "api_base": s.api_base_effective(),
            "api_model": s.api_model,
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        })

    def state(self, ctx) -> Response:
        settings = self.settings()
        items = []
        for ws in discover(settings.workspace_root_path()):
            info = ws.info()
            info.pop("audio", None)
            items.append(info)
        running = self.jobs.running()
        return json_response({
            "ok": True,
            "workspaces": items,
            "settings": public_settings(settings),
            "jobs": self.jobs.list(),
            "running": running.snapshot(0) | {"logs": []} if running else None,
            "root": str(settings.workspace_root_path()),
        })

    def settings_get(self, ctx) -> Response:
        return json_response({"ok": True, "settings": public_settings(self.settings())})

    def settings_save(self, ctx) -> Response:
        incoming = (ctx.json or {}).get("settings") or ctx.json or {}
        merged = merge_settings(self.settings(), incoming)
        save_settings(merged)
        return json_response({"ok": True, "settings": public_settings(merged)})

    # ---------------------------------------------------------------- 报告 / 大模型
    def templates(self, ctx) -> Response:
        from ..core.adapt import TIERS  # noqa: PLC0415
        from ..core.providers import WIRES, presets  # noqa: PLC0415
        from ..core.templates import EXPORT_ALIAS, list_templates  # noqa: PLC0415

        settings = self.settings()
        return json_response({
            "ok": True,
            "templates": list_templates(),
            "exports": sorted(set(EXPORT_ALIAS.values())) + sorted(EXPORT_ALIAS),
            "engines": [
                {"id": "doc", "label": "整篇生成（推荐）"},
                {"id": "structured", "label": "分段拼装（旧）"},
            ],
            "modes": [
                {"id": "auto", "label": "按模型自动（推荐）"},
                {"id": "paged", "label": "逐页写解说再装配"},
                {"id": "doc", "label": "一次写整篇"},
            ],
            "profiles": [{"id": "auto", "label": "自动判断"}] + [
                {"id": t, "label": t} for t in TIERS],
            "wires": [{"id": "auto", "label": "自动"}] + [
                {"id": w, "label": w} for w in WIRES],
            "presets": presets(),
            "current": settings.report_template,
            "current_engine": settings.report_engine,
            "current_mode": settings.report_mode,
            "current_profile": settings.report_profile,
            "current_wire": settings.api_wire,
        })

    def media_info(self, ctx) -> Response:
        """画面通道：有哪些 OCR 后端、三档模式说明；顺带报下载后端。"""
        from ..config import MEDIA_LABELS, MEDIA_MODES  # noqa: PLC0415
        from ..core import download as dl  # noqa: PLC0415
        from ..core.ocr import describe  # noqa: PLC0415

        info = describe()
        return json_response({
            "ok": True,
            "modes": [{"id": m, "label": MEDIA_LABELS[m]} for m in MEDIA_MODES],
            "engines": info.get("engines", []),
            "default_engine": info.get("default", ""),
            "windows_langs": info.get("windows_langs", []),
            "hint": info.get("hint", ""),
            "current": self.settings().media_mode,
            "download": dl.describe(),
            "download_dir": str(self.settings().download_dir_path()),
        })

    def ocr_preview(self, ctx) -> Response:
        """对工作区里的一帧跑一次 OCR，界面上可以直接看到「画面读出什么」。"""
        from ..core.ocr import ocr_image  # noqa: PLC0415

        payload = ctx.json or {}
        try:
            ws = self.workspace(payload.get("ws", ""))
        except FileNotFoundError as exc:
            return error_response(str(exc), 404)
        frame = payload.get("frame") or ""
        try:
            target = safe_join(ws.frames_dir, frame)
        except PermissionError:
            return error_response("非法的截图路径", 403)
        if not target.is_file():
            return error_response("截图不存在", 404)
        result = ocr_image(target, engine=self.settings().ocr_engine or "auto")
        return json_response({
            "ok": result["ok"],
            "frame": target.name,
            "engine": result["engine"],
            "ms": result["ms"],
            "lines": result["lines"][:40],
            "text": result["text"][:1200],
            "error": result["error"],
        })

    def llm_test(self, ctx) -> Response:
        from ..core.llm import LLMClient, LLMError  # noqa: PLC0415

        incoming = (ctx.json or {}).get("settings") or {}
        merged = merge_settings(self.settings(), incoming)
        client = LLMClient(merged.llm())
        try:
            result = client.test()
        except LLMError as exc:
            return json_response({"ok": False, "error": str(exc), "base": merged.api_base_effective()})
        result["base"] = merged.api_base_effective()
        result["model"] = merged.api_model
        result["key_hint"] = merged.api_key_hint()
        return json_response(result)

    # ---------------------------------------------------------------- 视频
    def pick_path(self, ctx) -> Response:
        """弹 Windows 原生选择框（服务端弹窗），返回本机绝对路径。"""
        from . import picker  # noqa: PLC0415

        payload = ctx.json or {}
        kind = str(payload.get("kind") or "video").lower()
        start = str(payload.get("start") or "")
        try:
            # 300 秒上限：对话框没人理也不该让这个请求一直挂着（无桌面会话会更快返回 fallback）
            result = picker.pick(kind, start, timeout=300.0)
        except Exception as exc:  # noqa: BLE001 - 弹窗失败不该 500
            return json_response({"ok": False, "fallback": True, "error": str(exc)})
        return json_response(result)

    def probe(self, ctx) -> Response:
        path = (ctx.json or {}).get("video", "")
        if not path:
            return error_response("缺少 video 参数")
        p = Path(path).expanduser()
        if not p.is_absolute():
            p = self.settings().workspace_root_path() / p
        try:
            meta = probe_video(p, self.settings().ffmpeg_path())
        except PipelineError as exc:
            return error_response(str(exc))
        meta["duration_text"] = time.strftime("%H:%M:%S", time.gmtime(meta.get("duration", 0)))
        meta["size_text"] = human_size(meta.get("size", 0))
        return json_response({"ok": True, "video": meta})

    def browse(self, ctx) -> Response:
        raw = (ctx.json or {}).get("path", "")
        if not raw:
            if hasattr(Path, "home"):
                start = Path.home()
            else:  # pragma: no cover
                start = self.root
            dirs = sorted({str(p.parent) for p in [start]})
            return json_response({
                "ok": True,
                "path": "",
                "parent": "",
                "dirs": [],
                "files": [],
                "suggest": [{"name": p.name, "path": str(p)} for p in self._known_dirs()],
            })
        target = Path(raw).expanduser()
        if not target.is_dir():
            return error_response(f"目录不存在：{raw}")
        dirs, files = [], []
        try:
            for child in sorted(target.iterdir(), key=lambda c: (not c.is_dir(), c.name.lower())):
                if child.name.startswith("."):
                    continue
                try:
                    if child.is_dir():
                        dirs.append({"name": child.name, "path": str(child)})
                    elif child.suffix.lower() in MEDIA_SUFFIXES:
                        files.append({
                            "name": child.name,
                            "path": str(child),
                            "size": child.stat().st_size,
                            "size_text": human_size(child.stat().st_size),
                            "kind": ("video" if child.suffix.lower() in VIDEO_SUFFIXES
                                     else "audio" if child.suffix.lower() in AUDIO_SUFFIXES
                                     else "subtitle"),
                        })
                except OSError:
                    continue
        except PermissionError:
            return error_response("没有权限读取该目录", 403)
        return json_response({
            "ok": True,
            "path": str(target),
            "parent": str(target.parent),
            "dirs": dirs[:300],
            "files": files[:300],
            "drives": self._drives() if str(target) == str(target.anchor) else [],
        })

    def _known_dirs(self) -> list[Path]:
        out = [Path.home()]
        for letter in "DEFGH":
            p = Path(f"{letter}:/Video")
            if p.is_dir():
                out.append(p)
        dl = Path.home() / "Downloads"
        if dl.is_dir():
            out.append(dl)
        return out

    @staticmethod
    def _drives() -> list[str]:
        return [f"{c}:\\" for c in "CDEFGH" if Path(f"{c}:/").exists()]

    # ---------------------------------------------------------------- 作业
    def job_create(self, ctx) -> Response:
        payload = ctx.json or {}
        action = payload.get("action", "full")
        merged = merge_settings(self.settings(), payload.get("settings") or {})
        # 前端把「当前选中的工作区」一起带上来：报告这类「再加工」就该跑在它上面，
        # 而不是跑在输出目录字段偶然解析出来的另一个目录里。
        target_ws = str(payload.get("ws") or "").strip()
        if target_ws:
            cand = Path(target_ws).expanduser()
            if not cand.is_absolute():
                cand = merged.workspace_root_path() / target_ws
            if not cand.exists():
                return error_response(f"工作区不存在：{target_ws}", 404)
            merged.out = str(cand)
        save_settings(merged)
        try:
            job = self.jobs.start(merged, action=action)
        except RuntimeError as exc:
            return error_response(str(exc), 409)
        return json_response({"ok": True, "job": job.snapshot(0)})

    def job_list(self, ctx) -> Response:
        return json_response({"ok": True, "jobs": self.jobs.list()})

    def job_get(self, ctx) -> Response:
        job = self.jobs.get(ctx.params.get("id", ""))
        if job is None:
            return error_response("作业不存在", 404)
        since = int(ctx.query.get("since", "0") or 0)
        return json_response({"ok": True, "job": job.snapshot(since)})

    def job_cancel(self, ctx) -> Response:
        ok = self.jobs.cancel(ctx.params.get("id", ""))
        return json_response({"ok": ok})

    def job_events(self, ctx) -> Response:
        job = self.jobs.get(ctx.params.get("id", ""))
        if job is None:
            return error_response("作业不存在", 404)
        since = int(ctx.query.get("since", "0") or 0)

        def stream(handler) -> None:
            handler.send_sse_headers()
            cursor = since
            idle = 0
            while True:
                snap = job.snapshot(cursor)
                logs = snap["logs"]
                if logs:
                    cursor = logs[-1]["seq"]
                handler.write_sse({
                    "type": "tick",
                    "status": snap["status"],
                    "stage": snap["stage"],
                    "stage_label": snap["stage_label"],
                    "progress": snap["progress"],
                    "message": snap["message"],
                    "elapsed": snap["elapsed"],
                    "error": snap["error"],
                    "result": snap["result"],
                    "done_stages": snap["done_stages"],
                    "logs": logs,
                    "finished": snap["finished"],
                })
                if snap["finished"]:
                    handler.write_sse({"type": "end", "status": snap["status"], "result": snap["result"],
                                       "action": snap.get("action", ""),
                                       "error": snap["error"]})
                    return
                idle += 1
                if idle % 40 == 0:
                    handler.write_sse({"type": "ping"})
                    idle = 0
                time.sleep(0.25)

        return Response(status=200, stream=stream, content_type="text/event-stream")

    # ---------------------------------------------------------------- 工作区
    def ws_info(self, ctx) -> Response:
        try:
            ws = self.workspace(ctx.params["name"])
        except FileNotFoundError as exc:
            return error_response(str(exc), 404)
        info = ws.info()
        info["artifacts"] = ws.artifacts()
        info["nested"] = ws.tree_artifacts()
        info["markdown_files"] = ws.markdown_files()
        info["manifest"] = ws.manifest()
        route_path = ws.root / "ai_input_package" / "route_result.json"
        info["route_result"] = {}
        if route_path.exists():
            try:
                info["route_result"] = json.loads(route_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        validation_path = ws.root / "target_output" / "validation_report.json"
        info["validation"] = {}
        if validation_path.exists():
            try:
                info["validation"] = json.loads(validation_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                pass
        return json_response({"ok": True, "workspace": info})

    def ws_frames(self, ctx) -> Response:
        try:
            ws = self.workspace(ctx.params["name"])
        except FileNotFoundError as exc:
            return error_response(str(exc), 404)
        return json_response({"ok": True, "frames": ws.frame_items()})

    def ws_list_dir(self, ctx) -> Response:
        try:
            ws = self.workspace(ctx.params["name"])
            sub = safe_join(ws.root, ctx.params.get("sub", ""))
        except (FileNotFoundError, PermissionError) as exc:
            return error_response(str(exc), 404)
        if not sub.is_dir():
            return error_response("目录不存在", 404)
        items = []
        for p in sorted(sub.iterdir(), key=lambda x: x.name):
            if p.is_file() and ctx.params.get("sub") == "frames":
                items.append({
                    "name": p.name,
                    "size": p.stat().st_size,
                    "url": f"/api/ws/{ws.root.name}/file/frames/{quote(p.name)}",
                })
            elif p.is_file():
                rel = p.relative_to(ws.root).as_posix()
                items.append({
                    "name": p.name,
                    "size": p.stat().st_size,
                    "url": f"/api/ws/{ws.root.name}/file/{quote(rel)}",
                    "download": f"/api/ws/{ws.root.name}/download/{quote(rel)}",
                })
        return json_response({"ok": True, "items": items})

    def ws_md(self, ctx) -> Response:
        try:
            ws = self.workspace(ctx.params["name"])
        except FileNotFoundError as exc:
            return error_response(str(exc), 404)
        name = ctx.query.get("name", "")
        path = ws.md_path(name or None)
        if path is None:
            return error_response("没有 Markdown 文件", 404)
        text = path.read_text(encoding="utf-8", errors="ignore")
        return json_response({
            "ok": True,
            "name": path.name,
            "size": path.stat().st_size,
            "text": text,
            "updated": time.strftime("%H:%M:%S", time.localtime(path.stat().st_mtime)),
        })

    def ws_file(self, ctx) -> Response:
        try:
            ws = self.workspace(ctx.params["name"])
            target = safe_join(ws.root, unquote(ctx.params.get("path", "")))
        except (FileNotFoundError, PermissionError) as exc:
            return error_response(str(exc), 404)
        return file_response(target)

    def ws_download(self, ctx) -> Response:
        try:
            ws = self.workspace(ctx.params["name"])
            target = safe_join(ws.root, unquote(ctx.params.get("path", "")))
        except (FileNotFoundError, PermissionError) as exc:
            return error_response(str(exc), 404)
        return file_response(target, download=True)

    def ws_zip(self, ctx) -> Response:
        try:
            ws = self.workspace(ctx.params["name"])
        except FileNotFoundError as exc:
            return error_response(str(exc), 404)
        dest = ws.root / f"{ws.root.name}.zip"
        try:
            export_zip(ws, dest)
        except OSError as exc:
            return error_response(f"打包失败：{exc}")
        return file_response(dest, download=True, content_type="application/zip")

    def ws_delete(self, ctx) -> Response:
        try:
            ws = self.workspace(ctx.params["name"])
        except FileNotFoundError as exc:
            return error_response(str(exc), 404)
        try:
            remove_workspace(ws.root)
        except OSError as exc:
            return error_response(f"删除失败：{exc}")
        return json_response({"ok": True})


@dataclass
class Ctx:
    method: str
    path: str
    query: dict[str, str]
    params: dict[str, str]
    json: dict | None
    body: bytes


ROUTES: list[tuple[str, str, str]] = [
    # method, pattern, api method name（具体路径必须排在通配路径之前）
    ("GET", "/api/health", "health"),
    ("GET", "/api/state", "state"),
    ("GET", "/api/settings", "settings_get"),
    ("POST", "/api/settings", "settings_save"),
    ("GET", "/api/templates", "templates"),
    ("GET", "/api/media", "media_info"),
    ("POST", "/api/ocr/preview", "ocr_preview"),
    ("POST", "/api/llm/test", "llm_test"),
    ("POST", "/api/probe", "probe"),
    ("POST", "/api/pick", "pick_path"),
    ("POST", "/api/browse", "browse"),
    ("POST", "/api/jobs", "job_create"),
    ("GET", "/api/jobs", "job_list"),
    ("GET", "/api/jobs/{id}/events", "job_events"),
    ("GET", "/api/jobs/{id}", "job_get"),
    ("POST", "/api/jobs/{id}/cancel", "job_cancel"),
    ("GET", "/api/ws/{name}/info", "ws_info"),
    ("GET", "/api/ws/{name}/frames", "ws_frames"),
    ("GET", "/api/ws/{name}/md", "ws_md"),
    ("GET", "/api/ws/{name}/file/{path}", "ws_file"),
    ("GET", "/api/ws/{name}/download/{path}", "ws_download"),
    ("GET", "/api/ws/{name}/list/{sub}", "ws_list_dir"),
    ("GET", "/api/ws/{name}/zip", "ws_zip"),
    ("DELETE", "/api/ws/{name}", "ws_delete"),
]
