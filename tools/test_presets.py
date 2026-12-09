# ruff: noqa: E402

import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sample_fixture import create_sample

from videotb import cli, config
from videotb.config import Settings
from videotb.core.pipeline import run, validate_report_config
from videotb.core.presets import PresetError, list_audience_presets, normalize_audience, resolve_presets
from videotb.core.report import generate_report
from videotb.core.templates import delete_template, save_template
from videotb.core.workspace import Workspace

MD, TEX, PDF, NB = "lesson.md", "lesson.tex", "lesson.pdf", "lesson.ipynb"
QUIZ = ("quiz.json", "quiz.csv")
BUNDLE = "bundle.zip"
PROJECT = "generated_project/"


class PresetTests(unittest.TestCase):
    def test_default_and_explicit_format_matrix(self):
        rows = {
            "academic": ("lecture_document", {
                "auto": (MD, (MD, TEX), (PDF,)),
                "markdown": (MD, (MD,), ()),
                "tex": (TEX, (MD, TEX), (PDF,)),
                "pdf": (PDF, (MD, TEX, PDF), ()),
            }),
            "dev": ("code_ipynb", {
                "auto": (NB, (MD, NB), ()),
                "markdown": (MD, (MD,), ()),
                "ipynb": (NB, (MD, NB), ()),
                "langchain_project": (PROJECT, (MD, PROJECT), ()),
                "langgraph_project": (PROJECT, (MD, PROJECT), ()),
            }),
            "enterprise": ("software_manual_docx", {
                "auto": (MD, (MD, *QUIZ, BUNDLE), (TEX, PDF)),
                "markdown": (MD, (MD, *QUIZ, BUNDLE), ()),
                "tex": (TEX, (MD, TEX, *QUIZ, BUNDLE), (PDF,)),
                "pdf": (PDF, (MD, TEX, PDF, *QUIZ, BUNDLE), ()),
                "bundle": (BUNDLE, (MD, *QUIZ, BUNDLE), (TEX, PDF)),
            }),
            "creator": ("general_markdown", {
                "auto": (MD, (MD, BUNDLE), ()),
                "markdown": (MD, (MD,), ()),
                "bundle": (BUNDLE, (MD, BUNDLE), ()),
            }),
        }
        catalog = list_audience_presets()
        self.assertEqual([item["id"] for item in catalog], list(rows))
        for item in catalog:
            self.assertTrue(item["name"] and item["prompt"] and item["missing_evidence"])
            preset = item["id"]
            base, combinations = rows[preset]
            self.assertEqual(set(item["allowed_exports"]), set(combinations) - {"auto"})
            for export, expected in combinations.items():
                with self.subTest(preset=preset, export=export):
                    plan, = resolve_presets(preset, export=export)
                    self.assertEqual(plan.preset_version, "1.1" if preset == "academic" else "1.0")
                    self.assertEqual((plan.primary, plan.files, plan.optional_files), expected)
                    self.assertEqual(plan.template_id, export if export.endswith("_project") else base)
                    self.assertEqual(plan.requested_export, export)
                    self.assertEqual(plan.pdf_required, export == "pdf")
                    self.assertEqual(plan.pdf_enabled, export == "pdf" or bool(plan.optional_files))

    def test_template_precedence_and_conflict_matrix(self):
        plan, = resolve_presets("academic", template_id="physics_course_tex", export="markdown")
        self.assertEqual((plan.template_id, plan.primary), ("physics_course_tex", MD))
        plan, = resolve_presets("dev", template_id="langgraph_project")
        self.assertEqual((plan.template_id, plan.primary), ("langgraph_project", PROJECT))
        for audience, options, field in [
            ("academic", {"export": "ipynb"}, "report_export"),
            ("dev", {"template_id": "langchain_project", "export": "markdown"}, "report_export"),
            ("dev", {"template_id": "code_ipynb", "export": "langgraph_project"}, "report_template"),
            ("enterprise", {"template_id": "lecture_document"}, "report_template"),
            ("creator", {"export": "pdf"}, "report_export"),
            ("creator", {"engine": "structured"}, "report_engine"),
            ("academic", {"media_mode": "vision"}, "media_mode"),
            ("enterprise", {"export": "pdf", "pdf": False, "pdf_explicit": True}, "report_pdf"),
            ([], {"export": "pdf"}, "report_export"),
        ]:
            with self.subTest(audience=audience, options=options), self.assertRaises(PresetError) as caught:
                resolve_presets(audience, **options)
            self.assertEqual(caught.exception.status, 422)
            self.assertEqual(caught.exception.code, "preset_conflict")
            self.assertIn(field, [item["field"] for item in caught.exception.conflicts])
            self.assertTrue(caught.exception.allowed)
        plan, = resolve_presets("academic", export="pdf", pdf=False)
        self.assertTrue(plan.pdf_required and plan.pdf_enabled)
        plan, = resolve_presets("academic", pdf=False)
        self.assertEqual((plan.files, plan.optional_files), ((MD, TEX), ()))
        self.assertEqual([p.audience_preset for p in resolve_presets(["academic", "creator"], export="markdown")],
                         ["academic", "creator"])
        with self.assertRaises(PresetError) as caught:
            resolve_presets(["academic", "dev"], export="tex")
        self.assertEqual([item["audience_preset"] for item in caught.exception.conflicts], ["dev"])

    def test_normalization_and_legacy_settings(self):
        for raw, expected in [
            ("academic", ["academic"]), ("auto", []), ([], []), (["auto"], []),
            (["creator", "academic", "creator", "dev"], ["creator", "academic", "dev"]),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(normalize_audience(raw), expected)
                self.assertEqual(Settings.from_dict({"audience_preset": raw}).to_dict()["audience_preset"], expected)
        for raw in ("designer", "", ["dev", "auto"], ["auto", "auto"], [False], None, {"id": "dev"}):
            with self.subTest(raw=raw), self.assertRaises(PresetError) as caught:
                Settings.from_dict({"audience_preset": raw})
            self.assertEqual((caught.exception.code, caught.exception.status), ("invalid_audience", 400))
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            path.write_text('{"version": 1, "settings": {"report_template": "lecture"}}', encoding="utf-8")
            with patch.object(config, "CONFIG_FILE", path):
                settings = config.load_settings()
        self.assertEqual((settings.audience_preset, settings.report_template), ([], "detailed_lecture_notes"))
        self.assertEqual(resolve_presets(settings.audience_preset), ())

    def test_unknown_formats_and_deleted_custom_templates(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(config, "APP_DIR", Path(temporary)):
            custom = save_template({"name": "测试", "user_prompt": "生成摘要"}).template_id
            with self.assertRaises(PresetError) as incompatible:
                resolve_presets("creator", template_id=custom)
            self.assertEqual(incompatible.exception.code, "preset_conflict")
            delete_template(custom)
            for request, code in [
                ({"report_template": custom}, "unknown_template"),
                ({"report_template": "../foreign"}, "unknown_template"),
                ({"report_export": "html"}, "unknown_export"),
            ]:
                with self.subTest(request=request), self.assertRaises(PresetError) as caught:
                    settings = Settings.from_dict({"audience_preset": ["creator"], **request})
                    validate_report_config(settings, "report")
                self.assertEqual((caught.exception.code, caught.exception.status), (code, 400))

    def test_preflight_precedes_download_and_transcription(self):
        with tempfile.TemporaryDirectory() as temporary:
            out = Path(temporary) / "candidate"
            settings = Settings(video_url="https://example.invalid/video.mp4", out=str(out), auto_report=True,
                                audience_preset=["academic", "dev"], report_export="tex")
            with (patch("videotb.core.download.download") as download,
                  patch("videotb.core.pipeline.transcribe") as transcribe,
                  self.assertRaises(PresetError)):
                run(settings)
            download.assert_not_called()
            transcribe.assert_not_called()
            self.assertFalse(out.exists())
            self.assertEqual(validate_report_config(settings, "transcribe"), ())
        settings = Settings(audience_preset=["academic"], report_export="pdf")
        with patch("videotb.core.exporters.find_latex", return_value=""), self.assertRaises(PresetError) as caught:
            validate_report_config(settings, "report")
        self.assertEqual((caught.exception.code, caught.exception.status), ("missing_capability", 422))

    def test_cli_report_and_run_manifests(self):
        with tempfile.TemporaryDirectory() as temporary:
            ws = Workspace(create_sample(Path(temporary)))
            settings = Settings(audience_preset=["dev"], media_mode="off", report_offline=True, report_pdf=False)
            with patch("videotb.cli.load_settings", return_value=settings), patch("videotb.cli.save_settings") as save:
                with redirect_stdout(StringIO()):
                    code = cli.main(["report", str(ws.root), "--audience", "academic", "--audience", "creator",
                                     "--audience", "academic", "--export", "markdown"])
                self.assertEqual(code, 0)
                manifest = ws.manifest()
                self.assertEqual(manifest["audience_preset"], ["academic", "creator"])
                deliveries = {item["audience_preset"]: item for item in manifest["deliveries"]}
                self.assertEqual(set(deliveries), {"academic", "creator"})
                self.assertEqual(deliveries["academic"]["template_id"], "lecture_document")
                self.assertEqual(Path(deliveries["academic"]["primary"]).name, MD)
                self.assertEqual([item["status"] for item in manifest["delivery_attempts"]],
                                 ["published", "published"])
                with redirect_stdout(StringIO()):
                    code = cli.main(["run", "--action", "report", "--out", str(ws.root), "--audience", "auto"])
                self.assertEqual(code, 0)
                self.assertEqual(ws.manifest()["audience_preset"], [])
                self.assertEqual(save.call_args.args[0].audience_preset, ["dev"])

    def test_report_honors_explicit_markdown_with_native_notebook_template(self):
        with tempfile.TemporaryDirectory() as temporary:
            ws = Workspace(create_sample(Path(temporary)))
            result = generate_report(ws, audience_preset="dev", export="markdown", media_mode="off", pdf=False)
            self.assertTrue(result["validation"]["passed"], result["validation"]["errors"])
            self.assertEqual((result["template_id"], result["export_type"]), ("code_ipynb", "markdown"))
            self.assertEqual(result["deliverables"], [MD])

    def test_primary_artifacts_distinguish_default_tex_from_required_pdf(self):
        with tempfile.TemporaryDirectory() as temporary:
            ws = Workspace(create_sample(Path(temporary)))
            result = generate_report(ws, audience_preset="academic", media_mode="off", pdf=False)
            self.assertTrue(result["validation"]["passed"], result["validation"]["errors"])
            self.assertEqual(Path(result["target"]).name, MD)
            self.assertCountEqual(result["deliverables"], [MD, TEX])
            with (patch("videotb.core.exporters.find_latex", return_value="test-latex"),
                  patch("videotb.core.exporters.compile_tex", return_value=(None, "编译错误"))):
                failed = generate_report(ws, audience_preset="academic", export="pdf", media_mode="off")
            self.assertFalse(failed["validation"]["passed"])
            self.assertTrue(any(PDF in error for error in failed["validation"]["errors"]))
            self.assertEqual(failed["deliverables"], [])
            self.assertTrue(Path(result["target"]).is_file())

    def test_source_and_wheel_resources_match(self):
        # Build and unpack away from the checkout, so the second process cannot use root templates.
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            build = root / "source"
            shutil.copytree(ROOT / "src" / "videotb", build / "src" / "videotb",
                            ignore=shutil.ignore_patterns("__pycache__"))
            for name in ("pyproject.toml", "README.md"):
                shutil.copy2(ROOT / name, build / name)
            build_code = "import sys; from setuptools.build_meta import build_wheel; build_wheel(sys.argv[1])"
            built = subprocess.run([sys.executable, "-X", "utf8", "-c", build_code, str(root)],
                                   cwd=build, capture_output=True, text=True, encoding="utf-8", timeout=60)
            self.assertEqual(built.returncode, 0, built.stdout + built.stderr)
            installed = root / "installed"
            with ZipFile(next(root.glob("videotb-*.whl"))) as wheel:
                wheel.extractall(installed)
            code = (
                "import json, sys\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from videotb.core.presets import list_audience_presets, resolve_presets\n"
                "catalog = list_audience_presets()\n"
                "plans = resolve_presets([item['id'] for item in catalog])\n"
                "print(json.dumps([catalog, [plan.to_dict() for plan in plans]]))\n"
            )
            output = subprocess.check_output([sys.executable, "-I", "-c", code, str(installed)], cwd=root,
                                             text=True, encoding="utf-8", timeout=30)
        catalog = list_audience_presets()
        plans = resolve_presets([item["id"] for item in catalog])
        self.assertEqual(json.loads(output), [catalog, [plan.to_dict() for plan in plans]])


if __name__ == "__main__":
    unittest.main()
