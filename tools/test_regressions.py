# -*- coding: utf-8 -*-
"""安全与数据一致性回归测试（本地、离线）。

覆盖本轮修复：
- manifest/job 快照不再包含明文 API Key
- `/ws/<name>/md` 拒绝路径遍历
- 跨站请求被拒绝且不再返回通配 CORS
- 截断下载不会报成功
- VTT/Whisper JSON 字幕解析
- 旧 PDF 不会被当作本次编译产物
- close auto tune 时 fixed_interval=0 的安全默认
"""
from __future__ import annotations

import http.server
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
import wave
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from videotb import cli, config as cfg  # noqa: E402
from videotb.config import Settings, autotune, is_local_base, save_settings  # noqa: E402
from videotb.core import PipelineError  # noqa: E402
from videotb.core.download import download  # noqa: E402
from videotb.core.providers import provider_of  # noqa: E402
from videotb.core.exporters import compile_tex, find_latex  # noqa: E402
from videotb.core.frames import extract_frames  # noqa: E402
from videotb.core.pipeline import _write_manifest, run  # noqa: E402
from videotb.core import transcribe as tr  # noqa: E402
from videotb.core.rough import parse_srt  # noqa: E402
from videotb.core.workspace import Workspace  # noqa: E402
from videotb.server.api import file_response  # noqa: E402
from videotb.server.app import build_server  # noqa: E402
from videotb.server.jobs import Job, JobManager  # noqa: E402


class _TruncatedHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "1000")
        self.end_headers()
        self.wfile.write(b"x" * 10)

    def log_message(self, *args):
        pass


class RegressionTests(unittest.TestCase):
    def test_working_file_html_downloads_as_attachment(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "preview.html"
            path.write_text("<p>预览</p>", encoding="utf-8")
            result = file_response(path)
            archive = Path(temporary) / "archive.zip"
            archive.write_bytes(b"PK")
            bundle = file_response(archive, download=True, content_type="application/zip")
        self.assertEqual(result.content_type, "application/octet-stream")
        self.assertEqual(result.headers["X-Content-Type-Options"], "nosniff")
        self.assertTrue(result.headers["Content-Disposition"].startswith("attachment;"))
        self.assertEqual(bundle.content_type, "application/zip")
        self.assertTrue(bundle.headers["Content-Disposition"].startswith("attachment;"))

    def test_tex_compile_uses_distribution_specific_restrictions(self):
        for distribution, expected in (
            ("MiKTeX-XeTeX", ("-disable-write18", "-dont-parse-first-line")),
            ("XeTeX (TeX Live)", ("-no-shell-escape", "-no-parse-first-line")),
        ):
            with self.subTest(distribution=distribution), tempfile.TemporaryDirectory() as temporary:
                path = Path(temporary) / "lesson.tex"
                with patch("videotb.core.exporters.find_latex", return_value="xelatex"), patch(
                    "videotb.core.exporters._compile_process",
                    side_effect=[subprocess.CompletedProcess([], 0, distribution), subprocess.CompletedProcess([], 1, "")],
                ) as launched:
                    compile_tex(path)
                self.assertEqual(launched.call_args.args[0][1:3], list(expected))

    def test_secret_redaction(self):
        settings = Settings(api_key="sk-TEST-SECRET-123456")
        self.assertEqual(settings.redacted_dict()["api_key"], "***")
        job = Job("job", "full", settings.redacted_dict())
        self.assertNotIn("api_key", job.snapshot(0)["params"])

    def test_manifest_file_is_redacted_on_read(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Workspace(Path(td) / "ws").ensure()
            (ws.root / "manifest.json").write_text(json.dumps(
                {"settings": {"api_key": "sk-MANIFEST-123"}}), encoding="utf-8")
            self.assertEqual(ws.manifest()["settings"]["api_key"], "***")

    def test_clean_markdown_keeps_content_heading(self):
        from videotb.core.generation import clean_markdown

        text = "以下是本讲要点\n\n第一段正文内容"
        self.assertTrue(clean_markdown(text).startswith("以下是本讲要点"))

    def test_packaged_templates_match_source_copy(self):
        root = ROOT / "templates"
        packaged = ROOT / "src" / "videotb" / "templates"
        self.assertTrue(packaged.is_dir())
        for source in sorted(root.glob("*")):
            if source.is_file():
                target = packaged / source.name
                self.assertTrue(target.exists(), source.name)
                self.assertEqual(
                    source.read_text(encoding="utf-8").replace("\r\n", "\n"),
                    target.read_text(encoding="utf-8").replace("\r\n", "\n"),
                    source.name,
                )

    def test_md_path_rejects_escape(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ws = Workspace(root / "ws").ensure()
            (root / "secret.txt").write_text("secret", encoding="utf-8")
            self.assertIsNone(ws.md_path("../../secret.txt"))
            self.assertIsNone(ws.md_path(str(root / "secret.txt")))

    def test_vtt_and_json_parse(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            vtt = root / "x.vtt"
            vtt.write_text("WEBVTT\n\n00:00.000 --> 00:02.000\nhello\n", encoding="utf-8")
            self.assertEqual(parse_srt(vtt), [{"start": 0.0, "end": 2.0, "text": "hello"}])
            js = root / "x.json"
            js.write_text(json.dumps({"segments": [
                {"start": 1, "end": 2, "text": "world"}]}), encoding="utf-8")
            self.assertEqual(parse_srt(js), [{"start": 1.0, "end": 2.0, "text": "world"}])

    def test_truncated_download_fails(self):
        with tempfile.TemporaryDirectory() as td:
            server = socketserver.TCPServer(("127.0.0.1", 0), _TruncatedHandler)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                with self.assertRaises(PipelineError):
                    download(f"http://127.0.0.1:{port}/clip.mp4", Path(td), title="clip")
            finally:
                server.shutdown()
                server.server_close()

    def test_stale_pdf_is_not_returned(self):
        if not find_latex():
            self.skipTest("未安装 LaTeX")
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tex = root / "lesson.tex"
            pdf = root / "lesson.pdf"
            tex.write_text("not latex", encoding="utf-8")
            pdf.write_bytes(b"OLD")
            result, _ = compile_tex(tex, timeout=10)
            self.assertIsNone(result)
            self.assertFalse(pdf.exists())

    def test_host_matching_is_not_substring_based(self):
        self.assertFalse(is_local_base("https://evil10.example/v1"))
        self.assertFalse(bool(provider_of("https://api.deepseek.com.evil/v1")))
        old = os.environ.get("DEEPSEEK_API_KEY")
        os.environ["DEEPSEEK_API_KEY"] = "sk-ENV-LEAK"
        try:
            settings = Settings(api_provider="deepseek", api_key="",
                                api_base="https://evil10.example/v1")
            self.assertEqual(settings.api_key_effective(), "")
            self.assertEqual(Settings(api_provider="deepseek", api_key="",
                                      api_base="http://api.deepseek.com/v1").api_key_effective(), "")
            self.assertEqual(Settings(api_provider="deepseek", api_key="",
                                      api_base="https://x.api.deepseek.com/v1").api_key_effective(), "")
        finally:
            if old is None:
                os.environ.pop("DEEPSEEK_API_KEY", None)
            else:
                os.environ["DEEPSEEK_API_KEY"] = old

    def test_failed_transcribe_keeps_previous_output(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            audio = root / "audio" / "clip.wav"
            audio.parent.mkdir()
            with wave.open(str(audio), "wb") as handle:
                handle.setnchannels(1)
                handle.setsampwidth(2)
                handle.setframerate(16000)
                handle.writeframes(b"\0\0" * 1600)
            out = root / "transcript"
            out.mkdir()
            old_txt = out / "clip.txt"
            old_srt = out / "clip.srt"
            old_txt.write_text("old transcript", encoding="utf-8")
            old_srt.write_text("1\n00:00:00,000 --> 00:00:01,000\nold\n", encoding="utf-8")
            with patch.object(tr, "_run_once", return_value=(1, ["fatal"])):
                with self.assertRaises(PipelineError):
                    tr.transcribe(audio, out, model_name="small", model_dir=root / "models")
            self.assertTrue(old_txt.exists())
            self.assertTrue(old_srt.exists())

    def test_failed_frame_extraction_keeps_previous_frames(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            video = root / "bad.mp4"
            video.write_bytes(b"not a video")
            frames = root / "frames"
            frames.mkdir()
            old = frames / "frame_0001_000000s.jpg"
            old.write_bytes(b"old")
            with self.assertRaises(PipelineError):
                extract_frames(video, frames, fixed_interval_sec=10)
            self.assertTrue(old.exists())

    def test_manifest_does_not_keep_stale_error_or_report(self):
        with tempfile.TemporaryDirectory() as td:
            ws = Workspace(Path(td) / "ws").ensure()
            settings = Settings()
            _write_manifest(ws, settings, status="done",
                            extra={"report": {"target": "x"}, "steps": ["report"]})
            _write_manifest(ws, settings, status="error", extra={"error": "boom"})
            _write_manifest(ws, settings, status="running")
            _write_manifest(ws, settings, status="done",
                            extra={"report": {}, "steps": []})
            data = json.loads((ws.root / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "done")
            self.assertNotIn("error", data)
            self.assertNotIn("report", data)
            self.assertEqual(data.get("steps"), [])

    def test_incompatible_report_config_fails_before_heavy_work(self):
        cases = [
            ({"media_mode": "vision", "report_engine": "doc"}, "vision 仅支持 structured"),
            ({"report_engine": "structured", "report_template": "math_course_tex"}, "structured 引擎只支持"),
            ({"report_template": "custom_0123456789ab", "report_offline": True}, "自定义模板需要调用模型"),
        ]
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            video = root / "clip.mp4"
            video.touch()
            for source in ({"video_url": "https://example.invalid/clip.mp4"}, {"video": str(video)}):
                for options, error in cases:
                    with (
                        self.subTest(source=source, options=options),
                        patch("videotb.core.download.download") as download_video,
                        patch("videotb.core.pipeline.extract_audio") as extract_audio,
                        patch("videotb.core.pipeline.transcribe") as transcribe,
                    ):
                        settings = Settings(out=str(root / "workspace"), auto_report=True, **source, **options)
                        with self.assertRaisesRegex(PipelineError, error):
                            run(settings, action="full")
                        download_video.assert_not_called()
                        extract_audio.assert_not_called()
                        transcribe.assert_not_called()
                        self.assertFalse(settings.out_dir().exists())

    def test_zero_interval_gets_safe_default(self):
        settings = Settings(auto_tune=False, fixed_interval=0, media_mode="auto")
        autotune(settings)
        self.assertGreater(settings.fixed_interval, 0)
        self.assertIn(settings.media_mode, ("ocr", "off"))

    def test_cross_site_api_is_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            old_app, old_config = cfg.APP_DIR, cfg.CONFIG_FILE
            cfg.APP_DIR = root / "app"
            cfg.CONFIG_FILE = cfg.APP_DIR / "config.json"
            cfg.APP_DIR.mkdir()
            workspace = root / "ws"
            workspace.mkdir()
            (workspace / "materials.md").write_text("# ok", encoding="utf-8")
            (root / "secret.txt").write_text("secret", encoding="utf-8")
            save_settings(Settings(workspace_root=str(root)))
            httpd, _ = build_server("127.0.0.1", 0)
            port = httpd.server_address[1]
            threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

            def request(path: str, origin: str | None = None, host: str | None = None):
                headers = {"Origin": origin} if origin else {}
                if host:
                    headers["Host"] = host
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=5) as response:
                        return response.status, dict(response.headers), response.read()
                except urllib.error.HTTPError as exc:
                    return exc.code, dict(exc.headers), exc.read()

            try:
                status, headers, _ = request("/api/health", origin="https://evil.example")
                self.assertEqual(status, 403)
                self.assertNotEqual(headers.get("Access-Control-Allow-Origin"), "*")
                # DNS rebinding: Host 与 Origin 都是攻击者域名。
                status, _, _ = request("/api/health", origin=f"http://evil.example:{port}",
                                       host=f"evil.example:{port}")
                self.assertEqual(status, 403)
                status, _, _ = request("/api/health", host="localhost:abc")
                self.assertEqual(status, 403)
                status, _, _ = request("/api/health")
                self.assertEqual(status, 200)
                status, _, _ = request("/api/ws/ws/md?name=../../secret.txt")
                self.assertIn(status, (403, 404))
            finally:
                httpd.shutdown()
                httpd.server_close()
                cfg.APP_DIR, cfg.CONFIG_FILE = old_app, old_config


class ReportFailureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.ws = Workspace(root / "workspace").ensure()
        subtitle = self.ws.transcript_dir / "clip.srt"
        subtitle.write_text("1\n00:00:00,000 --> 00:00:05,000\n测试字幕。\n", encoding="utf-8")
        video = root / "clip.wav"
        video.touch()
        self.settings = Settings(
            out=str(self.ws.root), report_template="general_markdown", report_offline=True,
            media_mode="off", report_pdf=False, report_repair=False, auto_report=True,
        )
        self.full_args = [
            "run", "--action", "full", "--video", str(video), "--skip-whisper",
            "--transcript", str(subtitle), "--out", str(self.ws.root),
        ]
        self.full_settings = Settings.from_dict({
            **self.settings.to_dict(), "video": str(video), "skip_whisper": True, "transcript": str(subtitle),
        })
        _write_manifest(self.ws, self.settings, status="done")

    def _job(self, action):
        settings = self.full_settings if action == "full" else self.settings
        job = JobManager().start(settings, action=action)
        job.thread.join(timeout=10)
        self.assertFalse(job.thread.is_alive())
        return job

    def _cli(self, args):
        output = StringIO()
        with (
            patch.object(cli, "load_settings", return_value=self.settings),
            patch.object(cli, "save_settings"),
            redirect_stdout(output),
        ):
            code = cli.main(args)
        return code, output.getvalue()

    def _assert_manifest_error(self, reason):
        manifest = self.ws.manifest()
        self.assertEqual(manifest["status"], "error")
        self.assertIn(reason, manifest["error"])

    def test_report_validation_failure_is_job_error(self):
        with patch("videotb.core.generation.offline_document", return_value=("# 教材\n\nTODO: 待补", [])):
            job = self._job("report")

        self.assertEqual(job.status, "error")
        self.assertIs(job.result["report"]["validation"]["passed"], False)
        self.assertIn("TODO:", job.error)
        self._assert_manifest_error("TODO:")

    def test_report_validation_failure_exits_one(self):
        with patch("videotb.core.generation.offline_document", return_value=("# 教材\n\nTODO: 待补", [])):
            code, output = self._cli(["report", str(self.ws.root), "--offline", "--no-pdf"])

        self.assertEqual(code, 1, output)
        self.assertIn("TODO:", output)
        self._assert_manifest_error("TODO:")

    def test_full_report_skipped_is_job_error(self):
        reason = "模拟报告生成失败"
        with (
            patch("videotb.core.pipeline.probe_video", return_value={"has_video": False}),
            patch("videotb.core.pipeline.extract_audio"),
            patch("videotb.core.report.generate_report", side_effect=PipelineError(reason)) as generate,
        ):
            job = self._job("full")

        generate.assert_called_once()
        self.assertEqual(job.status, "error")
        self.assertEqual(job.result["report_skipped"], reason)
        self.assertIn(reason, job.error)
        self._assert_manifest_error(reason)
        self.assertTrue((self.ws.root / "materials.md").is_file())

    def test_full_report_skipped_exits_two(self):
        reason = "模拟报告生成失败"
        with (
            patch("videotb.core.pipeline.probe_video", return_value={"has_video": False}),
            patch("videotb.core.pipeline.extract_audio"),
            patch("videotb.core.report.generate_report", side_effect=PipelineError(reason)) as generate,
        ):
            code, output = self._cli(self.full_args)

        generate.assert_called_once()
        self.assertEqual(code, 2, output)
        self.assertIn(reason, output)
        self._assert_manifest_error(reason)
        self.assertTrue((self.ws.root / "materials.md").is_file())

    def test_full_report_validation_failure_exits_one(self):
        reason = "模拟报告校验失败"
        with (
            patch("videotb.core.pipeline.probe_video", return_value={"has_video": False}),
            patch("videotb.core.pipeline.extract_audio"),
            patch("videotb.core.report.generate_report",
                  return_value={"validation": {"passed": False, "errors": [reason]}}) as generate,
        ):
            code, output = self._cli(self.full_args)

        generate.assert_called_once()
        self.assertEqual(code, 1, output)
        self._assert_manifest_error(reason)


if __name__ == "__main__":
    unittest.main(verbosity=2)
