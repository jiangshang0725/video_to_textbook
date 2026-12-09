# -*- coding: utf-8 -*-
"""标准库 HTTP 服务：路由 + 静态资源 + SSE。

只用 http.server，避免为了一个本地界面引入 fastapi/uvicorn/pydantic
（当前 pixi 环境里这三个都没有，离线也要能跑）。
"""

from __future__ import annotations

import json
import mimetypes
import os
import re
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from ..config import load_settings
from .. import __version__
from .api import ROUTES, Api, Ctx, Response, error_response

STATIC_DIR = Path(__file__).resolve().parent / "static"

_PATTERN_CACHE: dict[str, re.Pattern] = {}


def _compile(pattern: str) -> re.Pattern:
    """把 ``/api/ws/{name}/file/{path}`` 编译成正则。

    末尾的参数（如 {path}）允许包含斜杠，用来取任意层级的子路径。
    """
    if pattern not in _PATTERN_CACHE:
        regex = re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", pattern)
        tail = re.search(r"\(\?P<(\w+)>\[\^/\]\+\)$", regex)
        if tail and tail.group(1) == "path":  # 只有 {path} 允许跨目录
            regex = regex[: tail.start()] + f"(?P<{tail.group(1)}>.+)"
        _PATTERN_CACHE[pattern] = re.compile("^" + regex + "$")
    return _PATTERN_CACHE[pattern]


def match_route(method: str, path: str) -> tuple[str | None, dict[str, str]]:
    for r_method, r_pattern, handler in ROUTES:
        if r_method != method:
            continue
        m = _compile(r_pattern).match(path)
        if m:
            return handler, {k: unquote(v) for k, v in m.groupdict().items()}
    return None, {}


class Handler(BaseHTTPRequestHandler):
    server_version = f"videotb/{__version__}"
    api: Api  # injected in serve()

    # ------------------------------------------------------------- 基础
    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - 覆盖父类签名
        if "/api/jobs/" in self.path and "events" in self.path:
            return
        print(f"[web] {self.address_string()} {fmt % args}")

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:  # noqa: N802
        if not self._same_origin():
            self._send(error_response("不允许跨站请求", 403))
            return
        self.send_response(204)
        self.send_header("Allow", "GET,POST,DELETE,OPTIONS")
        self.end_headers()

    def _same_origin(self) -> bool:
        """拒绝浏览器发起的跨站 / DNS rebinding 请求。

        Host 头是客户端提供的，不能直接拿它和 Origin 比较；
        必须先确认 Host 本身是 loopback，再校验 Origin。
        """
        if (self.headers.get("Sec-Fetch-Site") or "").lower() == "cross-site":
            return False
        server_port = getattr(self.server, "server_address", ("", 0))[1]
        allow_remote = os.environ.get("VIDEOTB_ALLOW_REMOTE") == "1"
        try:
            host = self.headers.get("Host") or ""
            host_parsed = urlparse("//" + host)
            hostname = (host_parsed.hostname or "").lower()
            allowed_hosts = {"127.0.0.1", "localhost", "::1"}
            if not allow_remote and hostname not in allowed_hosts:
                return False
            if host_parsed.port and server_port and host_parsed.port != server_port:
                return False
            origin = self.headers.get("Origin")
            if not origin:
                return True
            parsed = urlparse(origin)
            origin_host = (parsed.hostname or "").lower()
            if not allow_remote and origin_host not in allowed_hosts:
                return False
            return not parsed.port or not server_port or parsed.port == server_port
        except ValueError:
            # 畸形 Host / Origin（如 localhost:abc）不能把连接线程打崩。
            return False

    # ------------------------------------------------------------- 分发
    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()}

        if path.startswith("/api/"):
            if not self._same_origin():
                self._send(error_response("不允许跨站请求", 403))
                return
            self._handle_api(method, path, query)
            return
        if method != "GET":
            self._send(error_response("不支持的请求", 405))
            return
        self._serve_static(path)

    def _handle_api(self, method: str, path: str, query: dict[str, str]) -> None:
        handler_name, params = match_route(method, path)
        if handler_name is None:
            self._send(error_response(f"未知接口：{method} {path}", 404))
            return

        body = b""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send(error_response("Content-Length 无效", 400))
            return
        max_body = 512 * 1024 if path == "/api/templates" or path.startswith("/api/templates/") else 32 * 1024 * 1024
        if length < 0 or length > max_body:
            self._send(error_response("请求体太大或长度无效", 413))
            return
        if length:
            body = self.rfile.read(length)
        payload = None
        if body:
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None

        ctx = Ctx(method=method, path=path, query=query, params=params, json=payload, body=body)
        try:
            response: Response = getattr(self.api, handler_name)(ctx)
        except FileNotFoundError as exc:
            response = error_response(str(exc), 404)
        except PermissionError as exc:
            response = error_response(str(exc), 403)
        except Exception as exc:  # noqa: BLE001 - 接口层兜底，避免整个服务挂掉
            import traceback

            traceback.print_exc()
            response = error_response(f"{type(exc).__name__}: {exc}", 500)

        if response.stream is not None:
            try:
                response.stream(self)
            except (BrokenPipeError, ConnectionResetError):
                pass
            return
        self._send(response)

    # ------------------------------------------------------------- 静态
    def _serve_static(self, path: str) -> None:
        rel = "index.html" if path in ("/", "") else path.lstrip("/")
        if rel.startswith("static/"):
            rel = rel[len("static/"):]
        target = (STATIC_DIR / rel).resolve()
        if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
            self._send(error_response("非法路径", 403))
            return
        if not target.is_file():
            # 前端是单页应用，未知路径回落 index.html
            if Path(path).suffix in ("", ".html"):
                target = STATIC_DIR / "index.html"
            else:
                self._send(error_response("资源不存在", 404))
                return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix in (".html", ".css", ".js", ".svg"):
            ctype += "; charset=utf-8"
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    # ------------------------------------------------------------- 响应
    def _send(self, response: Response) -> None:
        body = response.body
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in response.headers.items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ------------------------------------------------------------- SSE
    def send_sse_headers(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

    def write_sse(self, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False)
        self.wfile.write(f"data: {data}\n\n".encode("utf-8"))
        self.wfile.flush()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def build_server(host: str = "127.0.0.1", port: int = 8765) -> tuple[Server, Api]:
    api = Api()
    handler = type("BoundHandler", (Handler,), {"api": api})
    httpd = Server((host, port), handler)
    return httpd, api


def serve(host: str = "127.0.0.1", port: int = 8765, *, open_browser: bool = True) -> int:
    if host not in ("127.0.0.1", "localhost", "::1") and os.environ.get("VIDEOTB_ALLOW_REMOTE") != "1":
        print("拒绝在非本机地址启动：本地 API 没有远程认证。"
              "如确需局域网访问，请显式设置 VIDEOTB_ALLOW_REMOTE=1 并自行加反向代理认证。")
        return 2
    httpd, _ = build_server(host, port)
    url = f"http://{host}:{port}/"
    settings = load_settings()
    print("=" * 62)
    print("  videotb · 视频转图文教材 + 固定格式报告")
    print(f"  UI:        {url}")
    print(f"  输出根目录: {settings.workspace_root_path()}")
    print(f"  ffmpeg:    {settings.ffmpeg_path() or '未找到'}")
    print(f"  报告 API:  {settings.api_model} @ {settings.api_base_effective()}")
    print("  Ctrl+C 退出")
    print("=" * 62)

    if open_browser:
        threading.Thread(target=lambda: (time.sleep(0.8), webbrowser.open(url)), daemon=True).start()
    try:
        httpd.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n[web] 正在关闭…")
    finally:
        httpd.shutdown()
        httpd.server_close()
    return 0
