import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sample_fixture import create_sample
from videotb import cli, config
from videotb.config import Settings, migrate_settings
from videotb.core import Cancelled, PipelineError
from videotb.core import generation as gen
from videotb.core.exporters import md_to_tex
from videotb.core.llm import LLMConfig, Usage
from videotb.core.report import generate_report
from videotb.core.router import normalise, route
from videotb.core.templates import Template, load_template, save_template
from videotb.core.validate import validate_output
from videotb.core.workspace import Workspace


class OutputContractTests(unittest.TestCase):
    def test_pdf_preserves_ide_variables_alongside_real_math(self):
        code = chr(96)
        variables = "${DATE} ${TIME}"
        markdown = f"# IDE\n\n在模板里输入 {code}# @Time : {variables}{code}，公式仍可以用 $x+1$。"
        tex = md_to_tex(markdown)
        self.assertIn(r"\texttt{\# @Time : \$\{DATE\} \$\{TIME\}}", tex)
        self.assertIn("$x+1$", tex)

    def test_tex_derivation_checks_math_commands_before_rendering(self):
        with self.assertRaisesRegex(PipelineError, "不支持的 TeX 控制序列"):
            md_to_tex(r"# 讲义" + "\n\n" + r"$\unknownmacro{abc}$")
        self.assertIn(r"$\frac{1}{2}$", md_to_tex(r"比值 $\frac{1}{2}$。"))

    def test_default_and_explicit_template(self):
        self.assertEqual(Settings().report_template, "auto")
        settings = Settings(report_template="markdown_lesson")
        migrate_settings(settings)
        self.assertEqual(settings.report_template, "markdown_lesson")

    def test_doc_route_and_legacy_export_contract(self):
        cases = [
            ("auto", "auto", "math_derivation_tex", "tex", ["lesson.tex"]),
            ("lecture_document", "auto", "lecture_document", "markdown", ["lesson.md"]),
            ("lecture_document", "tex", "lecture_document", "tex", ["lesson.md", "lesson.tex"]),
            ("lecture_document", "ipynb", "lecture_document", "ipynb", ["lesson.md", "lesson.ipynb"]),
        ]
        for selected, requested, template_id, delivered, files in cases:
            with self.subTest(template=selected, export=requested), tempfile.TemporaryDirectory() as temporary:
                ws = Workspace(create_sample(Path(temporary)))
                result = generate_report(ws, template_id=selected, export=requested,
                                         media_mode="off", repair=False, pdf=False)

                route_file = ws.root / "ai_input_package" / "route_result.json"
                routing = json.loads(route_file.read_text(encoding="utf-8"))
                self.assertEqual(routing, result["route_result"])
                self.assertEqual(routing["video_type"], "math_derivation")
                self.assertEqual(routing["template_id"], template_id)
                self.assertEqual(routing["recommended_export_type"], delivered)
                self.assertEqual(result["template_id"], template_id)
                self.assertEqual(result["export_type"], delivered)
                self.assertCountEqual(result["deliverables"], files)
                target_dir = ws.root / "target_output"
                self.assertEqual(Path(result["target"]), target_dir / files[-1])
                for filename in files:
                    self.assertTrue((target_dir / filename).is_file(), filename)
                validation = json.loads((target_dir / "validation_report.json").read_text(encoding="utf-8"))
                self.assertTrue(validation["passed"], validation["errors"])
                if delivered == "tex":
                    self.assertIn(r"\documentclass", Path(result["target"]).read_text(encoding="utf-8"))
                if delivered == "ipynb":
                    notebook = json.loads(Path(result["target"]).read_text(encoding="utf-8"))
                    self.assertEqual(notebook["nbformat"], 4)
                    self.assertEqual({cell["cell_type"] for cell in notebook["cells"]}, {"markdown"})

    def test_pdf_keeps_markdown_and_tex_alongside_it(self):
        def compile_fixture(tex_path):
            self.assertIn(r"\documentclass", tex_path.read_text(encoding="utf-8"))
            pdf_path = tex_path.with_suffix(".pdf")
            pdf_path.write_bytes(b"%PDF-1.4\n")
            return pdf_path, ""

        with tempfile.TemporaryDirectory() as temporary:
            ws = Workspace(create_sample(Path(temporary)))
            with patch("videotb.core.exporters.compile_tex", side_effect=compile_fixture):
                result = generate_report(ws, template_id="lecture_document", export="tex",
                                         media_mode="off", repair=False, pdf=True)
            self.assertTrue(result["validation"]["passed"], result["validation"]["errors"])
            self.assertCountEqual(result["deliverables"], ["lesson.md", "lesson.tex", "lesson.pdf"])
            self.assertEqual(Path(result["pdf"]), ws.root / "target_output" / "lesson.pdf")
            self.assertTrue(Path(result["pdf"]).is_file())

    def test_legacy_project_exports_write_project_tree(self):
        class Model:
            cfg = LLMConfig(model="qwen3:0.6b")
            usage = Usage()

            def chat_json(self, messages):
                return {"video_type": "project_building"}

            def chat(self, messages, **kwargs):
                return ("# 工程示例\n\n" + "使用独立入口运行示例并检查控制台输出。" * 32
                        + '\n\n<file path="README.md">\n# 安装、运行和环境变量\n</file>'
                        + '\n<file path="src/main.py">\nprint(1)\n</file>')

        for export in ("langchain_project", "langgraph_project"):
            with self.subTest(export=export), tempfile.TemporaryDirectory() as temporary:
                ws = Workspace(create_sample(Path(temporary)))
                result = generate_report(ws, export=export, llm=Model(), media_mode="off", repair=False, pdf=False)
                self.assertEqual(result["template_id"], export)
                self.assertEqual(result["export_type"], "project")
                self.assertCountEqual(result["deliverables"], ["lesson.md", "generated_project"])
                self.assertTrue(result["validation"]["passed"], result["validation"]["errors"])
                project = ws.root / "target_output" / "generated_project"
                self.assertEqual(Path(result["target"]), project)
                self.assertTrue((project / "README.md").is_file())
                self.assertEqual((project / "src" / "main.py").read_text(encoding="utf-8").strip(), "print(1)")

    def test_structured_cli_keeps_root_markdown_and_json(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = create_sample(Path(temporary))
            output = StringIO()
            with patch.object(cli, "load_settings", return_value=Settings()), redirect_stdout(output):
                code = cli.main(["report", str(root), "--engine", "structured", "--offline", "--media", "off"])

            self.assertEqual(code, 0, output.getvalue())
            for name in ("report.md", "report.json"):
                self.assertIn(str(root / name), output.getvalue())
            self.assertIn("傅里叶系数", (root / "report.md").read_text(encoding="utf-8"))
            report = json.loads((root / "report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["template"], "course")
            self.assertEqual(report["generated_by"], "local")
            self.assertTrue(report["chapters"])

    def test_custom_template_used_end_to_end_with_explicit_selection(self):
        class Model:
            cfg = LLMConfig(model="qwen3:0.6b")
            usage = Usage()

            def chat(self, messages, **kwargs):
                self.messages = messages
                return "# 专题\n\n## 复习提纲\n\n用内积求傅里叶系数。"

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with patch.object(config, "APP_DIR", root / "config"):
                template = save_template({"name": "复习讲义", "user_prompt": "只输出复习提纲",
                                          "system_prompt": "使用准确术语", "required_sections": ["复习提纲"]})
                self.assertEqual(Settings.from_dict({"report_template": template.template_id}).report_template,
                                 template.template_id)
                auto = normalise({"template_id": template.template_id, "video_type": "theory"})
                self.assertEqual(auto["template_id"], "markdown_lesson")
                model = Model()
                workspace = Workspace(create_sample(root / "sample"))
                result = generate_report(workspace, engine="structured", mode="paged", template_id=template.template_id,
                                         media_mode="off", llm=model, pdf=False, repair=False)
                self.assertEqual(result["template_id"], template.template_id)
                self.assertTrue(result["validation"]["passed"], result["validation"])
                self.assertEqual(model.messages[0]["content"], "使用准确术语")
                self.assertIn("只输出复习提纲", model.messages[-1]["content"])
                self.assertIn("傅里叶系数", model.messages[-1]["content"])
                lesson = Path(result["target"])
                self.assertNotIn("../frames/", lesson.read_text(encoding="utf-8"))
                lesson.write_text("# 专题\n\n这个内容没有要求的章节标题。", encoding="utf-8")
                self.assertFalse(validate_output(lesson, load_template(template.template_id), {}, need_images=False)["passed"])

    def test_format_routes(self):
        for export, template in (("ipynb", "code_ipynb"), ("tex", "math_derivation_tex"),
                                 ("markdown", "math_course_markdown"),
                                 ("langgraph_project", "langgraph_project"),
                                 ("langchain_project", "langchain_project")):
            with self.subTest(export=export):
                result = normalise({"video_type": "math_derivation"}, export=export)
                self.assertEqual(result["template_id"], template)
                self.assertEqual(result["recommended_export_type"], export)

    def test_reference_subject_routes(self):
        for subject, template in (("math_course", "math_course_tex"),
                                  ("physics_course", "physics_course_tex"),
                                  ("politics_course", "politics_course_markdown"),
                                  ("theory", "markdown_lesson")):
            self.assertEqual(normalise({"video_type": subject})["template_id"], template)

    def test_router_receives_export(self):
        class Router:
            def chat_json(self, messages):
                self.prompt = messages[0]["content"]
                return {"video_type": "theory"}
        router = Router()
        route({"segments": []}, llm=router, export="ipynb")
        self.assertIn("用户指定导出格式：ipynb", router.prompt)

    def test_template_headings(self):
        template = load_template("markdown_lesson")
        self.assertIn("二、课程背景", template.required_sections)
        self.assertNotIn("二、预备知识", template.required_sections)
        for heading in template.required_sections:
            self.assertIn("## " + heading, template.user_prompt)

    def test_auto_retains_model_choice(self):
        selected = normalise({"video_type": "project_building", "template_id": "langgraph_project"},
                             template_id="auto")
        self.assertEqual(selected["template_id"], "langgraph_project")

    def test_project_setting_survives_validation(self):
        for export in ("langchain_project", "langgraph_project"):
            self.assertEqual(Settings.from_dict({"report_export": export}).report_export, export)

    def test_section_mentions_are_not_headings(self):
        with tempfile.TemporaryDirectory() as temporary:
            lesson = Path(temporary) / "lesson.md"
            template = Template("test", "test", required_sections=["学习目标"])
            lesson.write_text("# 教材\n学习目标\n```python\n## 学习目标\n```\n" + "正文" * 250,
                              encoding="utf-8")
            self.assertFalse(validate_output(lesson, template, {}, need_images=False)["passed"])
            lesson.write_text("# 教材\n## 一、学习目标\n" + "正文" * 250, encoding="utf-8")
            self.assertTrue(validate_output(lesson, template, {}, need_images=False)["passed"])

    def test_fences_and_shell(self):
        text = "# 教材\n\n```python\nprint(1)\n```"
        self.assertEqual(gen.clean_markdown(text), text)
        self.assertEqual(gen.clean_markdown("```markdown\n" + text + "\n```"), text)
        notebook = gen.to_notebook("# 安装\n```bash\npip install example\n```\n```python\nprint(1)\n```")
        code = [cell for cell in notebook["cells"] if cell["cell_type"] == "code"]
        self.assertEqual(len(code), 1)
        self.assertIn("print(1)", "".join(code[0]["source"]))

    def test_page_error_and_cancel(self):
        class Broken:
            def chat(self, *args, **kwargs):
                raise RuntimeError("401 invalid api key")
        index = {"segments": [{"segment_id": 1, "text": "测试"}]}
        with self.assertRaisesRegex(PipelineError, "401"):
            gen.paged_document(index, load_template("markdown_lesson"), {}, Broken())
        class Stopped:
            def chat(self, *args, **kwargs):
                raise Cancelled()
        with self.assertRaises(Cancelled):
            gen._merge_overview([], Stopped(), {}, ["概要"])

    def test_artifacts_and_image_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Workspace(create_sample(Path(temporary)))
            result = generate_report(workspace, template_id="lecture_document", export="tex",
                                     media_mode="off", pdf=False, repair=False)
            self.assertTrue(result["validation"]["passed"], result["validation"])
            self.assertEqual(Path(result["target"]).suffix, ".tex")
            for name in ("materials.md", "materials_index.json", "route_result.json"):
                self.assertTrue((workspace.root / "ai_input_package" / name).is_file())
            lesson = workspace.root / "target_output" / "lesson.md"
            self.assertIn("../ai_input_package/assets/sha256/", lesson.read_text(encoding="utf-8"))
            image = workspace.frame_files()[0].name
            body = "# 教材\n" + "正文" * 250 + f"\n![图](frames/{image})\n"
            lesson.write_text(body, encoding="utf-8")
            checked = validate_output(lesson, Template("test", "test"), {}, need_images=False)
            self.assertFalse(checked["passed"])
            lesson.write_text(gen.normalize_image_paths(body), encoding="utf-8")
            checked = validate_output(lesson, Template("test", "test"), {}, need_images=False)
            self.assertTrue(checked["passed"], checked)
            derived, _ = gen.write_derived(body + f"\n![图](../frames/{image})\n", lesson.parent, "教材", pdf=False)
            tex = Path(derived[0]["path"]).read_text(encoding="utf-8")
            self.assertNotIn("{frames/", tex)
            self.assertNotIn("../../frames/", tex)

    def test_no_video_and_fresh_raw(self):
        with tempfile.TemporaryDirectory() as temporary:
            workspace = Workspace(create_sample(Path(temporary)))
            for frame in workspace.frame_files():
                frame.unlink()
            with patch("videotb.core.frames.extract_frames", side_effect=AssertionError("不能抽帧")):
                first = generate_report(workspace, template_id="lecture_document", media_mode="off",
                                        pdf=False, repair=False)
            self.assertTrue(first["validation"]["passed"], first["validation"]["errors"])
            raw = workspace.root / "target_output" / gen.RAW_FILE
            raw.write_text("STALE", encoding="utf-8")
            second = generate_report(workspace, template_id="lecture_document", media_mode="off",
                                     pdf=False, repair=False)
            self.assertTrue(second["validation"]["passed"], second["validation"]["errors"])
            self.assertNotEqual(raw.read_text(encoding="utf-8"), "STALE")

    def test_narration_windows_keep_cues_and_use_real_image_time(self):
        index = {"segments": [
            {"segment_id": 1, "start": 0, "end": 60, "start_text": "00:00:00", "end_text": "00:01:00",
             "text": "先解释概念。", "image": "intro.jpg", "image_time": "00:00:30"},
            {"segment_id": 2, "start": 60, "end": 121, "start_text": "00:01:00", "end_text": "00:02:01",
             "text": "再给出实例。", "image": "late.jpg", "image_time": "00:02:02"},
        ]}
        packed = gen.narration_index(index, max_chars=900)
        self.assertEqual([section["text"] for section in packed["segments"]],
                         ["先解释概念。", "再给出实例。"])
        self.assertEqual(packed["segments"][-1]["end_text"], "00:02:01")
        headings = "## 三、分段详细讲解\n### 00:00:00 - 00:01:00：概念\n## 六、完整复习提纲\n"
        output, inserted, _ = gen.ensure_figures(headings, index, timed_only=True)
        self.assertEqual(inserted, 1)
        self.assertIn("intro.jpg", output)
        self.assertNotIn("late.jpg", output)

    def test_narration_timeline_rejects_sample_ranges_and_wrong_section(self):
        with tempfile.TemporaryDirectory() as temporary:
            lesson = Path(temporary) / "lesson.md"
            index = {"segmentation": "narration", "segments": [
                {"start_text": "00:06:00", "end_text": "00:07:40"},
            ]}
            template = Template("test", "test")
            for label, stamp, valid in (("二、整体内容概览", "00:07:40", False),
                                        ("三、分段详细讲解", "00:06:59", False),
                                        ("三、分段详细讲解", "00:07:40", True)):
                lesson.write_text(f"## {label}\n### 00:06:00 - {stamp}：总结\n" + "正文" * 250,
                                  encoding="utf-8")
                self.assertEqual(validate_output(lesson, template, index, need_images=False)["passed"], valid)

    def test_narration_numeric_homophone_needs_corroboration(self):
        text = "比如复1.8\n\n向量先反转方向\n\n再按1.8倍拉伸。或复1.8。另一个系数例如复2.2，待确认。"
        segment = {"start": 0, "end": 10, "start_text": "00:00:00", "end_text": "00:00:10", "text": text}
        result = gen.narration_index({"segments": [segment]}, max_chars=900)["segments"][0]["text"]
        self.assertIn("比如负1.8", result)
        self.assertIn("或负1.8", result)
        self.assertIn("例如复2.2", result)
        self.assertIn("比如复1.8", segment["text"])

    def test_numerical_review_cannot_replace_timestamps_or_inject_lines(self):
        class Reviewer:
            def chat(self, *args, **kwargs):
                return ('{"edits":[{"line":0,"replacement":"# 新标题"},'
                        '{"line":1,"replacement":"校对后\\n## 新章节"},'
                        '{"line":1,"replacement":"算例将向量乘以负标量，方向反转。"}]}')
        text = "### 00:00:00 - 00:02:00：数乘\n算例乘以 3。"
        revised, count = gen._audit_narration_examples(text, "源字幕", Reviewer(), max_tokens=100)
        self.assertEqual(revised, "### 00:00:00 - 00:02:00：数乘\n算例将向量乘以负标量，方向反转。")
        self.assertEqual(count, 1)


if __name__ == "__main__":
    unittest.main()
