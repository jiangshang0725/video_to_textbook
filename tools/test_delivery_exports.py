"""Offline acceptance cases for frozen audience delivery and export."""
from __future__ import annotations

import copy
import json
import shutil
import sys
import tempfile
import unittest
from importlib.util import find_spec
from pathlib import Path
from urllib.error import URLError
from unittest.mock import patch
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sample_fixture import create_sample
from videotb.config import Settings
from videotb.core.delivery_document import Catalog
from videotb.core.delivery_publication import (
    DeliveryConflict, RETENTION, find_entry, ptrs, retry_delivery, retry_record, snapshot,
)
from videotb.core.evidence import digest, read_json
from videotb.core.llm import LLMClient, LLMError
from videotb.core.presets import resolve_presets
from videotb.core.publication import publication_pointers, release_snapshot
from videotb.core.quiz_export import read_quiz_csv, write_quiz
from videotb.core.report import generate_report
from videotb.core.workspace import Workspace, export_zip

FENCE = chr(96) * 3
CODE = [
    f"{FENCE}python\nfrom math import sqrt\nbase = sqrt(9)\nprint(base)\n{FENCE}",
    f"{FENCE}py\nresult = base + 4\nprint(result)\n{FENCE}",
    f"{FENCE}powershell\nGet-ChildItem\n{FENCE}",
    f"{FENCE}python\nif invalid\n{FENCE}",
]
SOURCE = ["点击保存，随后看到状态显示为已保存。", "保留负号，计算 $-2+1=-1$。", *CODE]


class ModelFixture:
    def __init__(self, root, *, project=False, figure=False, compact=False):
        self.root = root
        self.project = project
        self.figure = figure
        self.compact = compact
        self.repair_flags = []
        self.image_parts = []

    def chat_json(self, messages, *, cancelled, max_tokens, repair=True):
        self.repair_flags.append(repair)
        content = messages[-1]["content"]
        selected_frame = None
        if isinstance(content, list):
            self.image_parts = [part for part in content if part["type"] == "image_url"]
            if self.figure and self.image_parts:
                selected_frame = content[1]["text"].split("：")[-1]
            content = content[0]["text"]
        pack = publication_pointers(self.root)[0]
        segment = next(item for item in pack["segments"] if item["cue_ids"])
        references = [{"segment_id": segment["segment_id"], "cue_ids": segment["cue_ids"], "frame_ids": []}]
        if self.compact:
            supplied = json.loads(content.splitlines()[-1])
            first = next(item for item in supplied if item["cues"])
            references = [item["id"] for item in first["cues"]]
        blocks = [
            {"kind": "objectives", "body": "复习开发示例。", "refs": references},
            {"kind": "environment", "body": "Python 环境。", "refs": []},
            {"kind": "explanation", "body": "示例计算一个值。", "refs": references},
            {"kind": "code", "body": CODE[0].split("\n", 1)[1].rsplit("\n", 1)[0],
             "language": "python", "refs": references},
        ]
        questions = []
        calculations = None
        if "可独立阅读的完整讲义" in content:
            source = SOURCE[1]
            blocks = [{"kind": kind, "body": source, "refs": references}
                      for kind in ("objectives", "concept", "conclusion")]
            blocks[1]["title"] = "如何保留计算中的负号"
            calculations = []
            if selected_frame:
                blocks[1]["body"] += " 对于缩放，$0<k<1$ 表示缩短。"
            questions.append(dict(type="short_answer", stem="计算结果是什么？", objective="保留负号",
                                  options=[], answer={"reference_text": source, "rubric": [source]},
                                  explanation=source, refs=references))
        if selected_frame:
            blocks.append(dict(kind="figure", body="可见的教学配图", frame_id=selected_frame, refs=[selected_frame]))
        elif self.figure and segment["frame_ids"]:
            fid = segment["frame_ids"][0]
            blocks.append({"kind": "figure", "body": "视频关键帧", "frame_id": fid, "refs": [
                {"segment_id": segment["segment_id"], "cue_ids": [], "frame_ids": [fid]}]})
        result = {"blocks": blocks, "questions": questions}
        if calculations is not None:
            result["calculations"] = calculations
        if self.project:
            result["project_files"] = {"README.md": "# 安装、运行和环境变量\n",
                                       "sample.py": "print(3)\n", "requirements.txt": ""}
        return result


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.ws = Workspace(create_sample(self.root / "fixture"))
        self.srt = self.ws.transcript_dir / "synthetic.srt"

    def seed(self):
        self.srt.write_text("\n\n".join(
            f"{i + 1}\n00:00:{i * 2:02},000 --> 00:00:{i * 2 + 2:02},000\n{text}"
            for i, text in enumerate(SOURCE)
        ) + "\n", encoding="utf-8")

    def generate(self, audience, **kwargs):
        options = {"media_mode": "off", "pdf": False, **kwargs}
        return generate_report(self.ws, audience_preset=audience, **options)

    def file(self, entry, name):
        return snapshot(self.ws.root, entry)[2][f"deliveries/{entry['run_id']}/{name}"][0]

    def test_academic_visual_selection_uses_one_request_and_frozen_artifact(self):
        self.seed()
        self.assertTrue(self.generate("academic", export="markdown")["validation"]["passed"])
        pack, _ = publication_pointers(self.ws.root)
        model = ModelFixture(self.ws.root, figure=True, compact=True)
        model.supports_lecture_images = True
        original = model.chat_json

        def select_via_refs(*args, **kwargs):
            payload = original(*args, **kwargs)
            figure, = [block for block in payload["blocks"] if block["kind"] == "figure"]
            figure.pop("frame_id")
            return payload

        with patch.object(model, "chat_json", side_effect=select_via_refs):
            result = self.generate("academic", export="markdown", llm=model, media_mode="ocr", repair=False)
        self.assertTrue(result["validation"]["passed"], result)
        self.assertEqual(model.repair_flags, [False])
        self.assertTrue(model.image_parts)
        self.assertLessEqual(len(model.image_parts), 12)
        self.assertTrue(all(part["image_url"]["url"].startswith("data:image/jpeg;base64,")
                            for part in model.image_parts))
        delivery = result["deliveries"][0]
        document = read_json(self.file(delivery, "document.json"))
        figure, = [block for block in document["blocks"] if block["kind"] == "figure"]
        frame = next(item for item in pack["frames"] if item["frame_id"] == figure["frame_id"])
        image = self.file(delivery, f"assets/{frame['sha256']}.jpg")
        self.assertEqual(digest(image.read_bytes()), frame["sha256"])
        self.assertIn(f"![可见的教学配图](assets/{frame['sha256']}.jpg)",
                      self.file(delivery, "lesson.md").read_text(encoding="utf-8"))
        text_model = ModelFixture(self.ws.root, compact=True)
        text_model.supports_lecture_images = True
        text_result = self.generate("academic", export="markdown", llm=text_model, media_mode="off", repair=False)
        self.assertTrue(text_result["validation"]["passed"], text_result)
        self.assertEqual(text_model.repair_flags, [False])
        self.assertEqual(text_model.image_parts, [])

    def test_lecture_recomputes_revenue_and_payback_before_publication(self):
        self.seed()
        model = ModelFixture(self.ws.root)
        original = model.chat_json
        calculations = [
            dict(id="total", op="add", operands=["2000", ["600", "700"], "3000", ["500", "1000"]],
                 places=0, unit="万元"),
            dict(id="payback", op="divide", operands=["40000", "@total"], places=1, unit="年"),
        ]

        def respond(*args, **kwargs):
            payload = original(*args, **kwargs)
            refs = payload["blocks"][1]["refs"]
            payload["blocks"].append(dict(kind="example", refs=refs,
                                          body="年收入 {{calc:total}}，简单静态回收期约 {{calc:payback}}。"))
            payload["calculations"] = calculations
            return payload

        with patch.object(model, "chat_json", side_effect=respond) as request:
            result = self.generate("academic", export="markdown", llm=model, repair=False)
            self.assertTrue(result["validation"]["passed"], result)
            entry = result["deliveries"][0]
            self.assertEqual(entry["validation"]["calculations_checked"], 2)
            self.assertEqual(request.call_count, 1)
            self.assertIn("年收入 6100–6700 万元，简单静态回收期约 6.0–6.6 年。",
                          self.file(entry, "lesson.md").read_text(encoding="utf-8"))
            pointer = ptrs(self.ws.root)["academic"]

            calculations[1]["operands"] = ["40000", ["-1", "1"]]
            rejected = self.generate("academic", export="markdown", llm=model, repair=False)
            self.assertFalse(rejected["validation"]["passed"])
            self.assertEqual(rejected["deliveries"], [])
            self.assertIn("除数区间包含零", rejected["delivery_attempts"][0]["error"])
            self.assertEqual(request.call_count, 2)
            self.assertEqual(ptrs(self.ws.root)["academic"], pointer)

    def test_lecture_rejects_wrong_percent_operation_and_conflicting_body(self):
        self.seed()
        model = ModelFixture(self.ws.root)
        original = model.chat_json
        calculations = [
            dict(id="yield", op="percent", operands=["@ratio"], places=2, unit="%"),
            dict(id="ratio", op="divide", operands=["1", "16.54"], places=4, unit=""),
            dict(id="spread", op="percent_difference", operands=["@yield", "2.83"],
                 places=2, unit="个百分点"),
            dict(id="unused", op="divide", operands=["3", "4"], places=2, unit=""),
        ]
        body = (r"$\frac{1}{16.54}={{calc:yield}}$，股债利差 {{calc:spread}}。"
                r"另例 $7.5\%-5\%=2.5$ 个百分点，12.5%-8%=4.5 个百分点。再例 $2^3=8$。")

        def respond(*args, **kwargs):
            payload = original(*args, **kwargs)
            payload["blocks"].append(dict(kind="example", refs=payload["blocks"][1]["refs"], body=body))
            payload["calculations"] = calculations
            return payload

        with patch.object(model, "chat_json", side_effect=respond) as request:
            result = self.generate("academic", export="markdown", llm=model, repair=False)
            self.assertTrue(result["validation"]["passed"], result)
            entry = result["deliveries"][0]
            self.assertIn(r"6.05\%$，股债利差 3.22 个百分点", self.file(entry, "lesson.md").read_text(encoding="utf-8"))
            self.assertGreater(entry["validation"]["numeric_equalities_checked"], 0)
            self.assertEqual(entry["validation"]["calculations_checked"], 3)
            self.assertEqual(entry["validation"]["numeric_equalities_pending"], 1)
            pointer = ptrs(self.ws.root)["academic"]

            for op, operands, bad_body, error in [
                ("divide", ["1", "16.54"], body, "须使用 percent"),
                ("percent", ["@ratio"], body.replace("16.54", "15.54"), "算式与结果不一致"),
                ("percent", ["@ratio"], body + "验算：2×3=5。", "算式与结果不一致"),
                ("percent", ["@spread"], body, "循环引用"),
            ]:
                with self.subTest(body=bad_body, op=op):
                    calculations[0].update(op=op, operands=operands)
                    good_body, body = body, bad_body
                    result = self.generate("academic", export="markdown", llm=model, repair=False)
                    body = good_body
                    self.assertEqual(result["deliveries"], [])
                    self.assertEqual(result["delivery_attempts"][0]["code"], "invalid_calculation")
                    self.assertIn(error, result["delivery_attempts"][0]["error"])
                    self.assertEqual(ptrs(self.ws.root)["academic"], pointer)
            self.assertEqual(request.call_count, 5)

    def test_lecture_checks_vector_components_and_reports_invalid_reference(self):
        self.seed()
        model = ModelFixture(self.ws.root, compact=True)
        original = model.chat_json
        formula = r"$2(3,0)^{\mathsf{T}}-(0,2)^{\mathsf{T}}=(6,-2)^{\mathsf{T}}$"
        body = formula
        invalid_ref = False

        def respond(*args, **kwargs):
            payload = original(*args, **kwargs)
            refs = ["c999"] if invalid_ref else payload["blocks"][1]["refs"]
            payload["blocks"].append(dict(kind="example", title="分量算例", refs=refs, body=body))
            return payload

        with patch.object(model, "chat_json", side_effect=respond) as request:
            result = self.generate("academic", export="markdown", llm=model, repair=False)
            self.assertTrue(result["validation"]["passed"], result)
            self.assertGreater(result["deliveries"][0]["validation"]["numeric_equalities_checked"], 0)
            self.assertNotIn("numeric_equalities_pending", result["deliveries"][0]["validation"])
            pointer = ptrs(self.ws.root)["academic"]
            for bad in (formula.replace("(6,-2)", "(6,2)"),
                        r"$=(1,2)+(3,4)$ 的分量组合给出 $(5,6)$。"):
                body = bad
                result = self.generate("academic", export="markdown", llm=model, repair=False)
                self.assertEqual(result["delivery_attempts"][0]["code"], "invalid_calculation")
                self.assertEqual(ptrs(self.ws.root)["academic"], pointer)
            invalid_ref = True
            result = self.generate("academic", export="markdown", llm=model, repair=False)
            failure = result["delivery_attempts"][0]
            self.assertEqual(failure["code"], "invalid_reference")
            self.assertIn("「分量算例」引用了未知编号 c999", failure["error"])
            self.assertEqual(ptrs(self.ws.root)["academic"], pointer)
            self.assertEqual(request.call_count, 4)

    def test_one_shot_lecture_skips_transport_and_json_retries(self):
        settings = Settings(report_repair=False)
        client = LLMClient(settings.llm())
        messages = [{"role": "user", "content": "Write the lesson."}]
        with patch("videotb.core.llm.urllib.request.urlopen", side_effect=URLError("offline")) as request:
            with self.assertRaises(LLMError):
                client.chat_json(messages, repair=False)
            request.assert_called_once()
        with patch.object(client, "chat", return_value="invalid json") as chat:
            with self.assertRaises(LLMError):
                client.chat_json(messages, repair=False)
            chat.assert_called_once()
        self.seed()
        model = ModelFixture(self.ws.root, compact=True)
        result = self.generate("academic", llm=model, export="markdown", repair=False)
        self.assertTrue(result["validation"]["passed"], result)
        self.assertEqual(model.repair_flags, [False])
        document = read_json(self.file(result["deliveries"][0], "document.json"))
        self.assertTrue(document["blocks"][0]["refs"][0]["segment_id"].startswith("seg_"))

    def test_opencode_stream_returns_one_complete_json_draft(self):
        client = LLMClient(Settings(api_provider="opencode-go", api_model="deepseek-v4.1-flash",
                                    api_wire="chat", report_repair=False).llm())
        choices = [
            {"delta": {"reasoning_content": "internal"}},
            {"delta": {"content": '{"ok":'}},
            {"delta": {"content": "true}"}},
            {"delta": {}, "finish_reason": "stop"},
        ]
        events = [f"data: {json.dumps({'choices': [choice]})}\n".encode() for choice in choices]
        events.append(b"data: [DONE]\n")
        self.assertEqual(client._read_chat_stream(events)["choices"][0]["message"]["content"], '{"ok":true}')
        with self.assertRaisesRegex(LLMError, "流提前断开"):
            client._read_chat_stream(events[:3])
        with patch.object(client, "_post", return_value=client._read_chat_stream(events)) as post:
            result = client.chat_json([{"role": "user", "content": "Return an object."}], repair=False)
        self.assertEqual(result, {"ok": True})
        post.assert_called_once()
        self.assertTrue(post.call_args.kwargs["stream"])
        self.assertEqual(post.call_args.args[1]["reasoning_effort"], "none")

    def test_academic_lecture_uses_topics_and_keeps_time_in_evidence(self):
        draft_result = self.generate("academic", export="markdown")
        excerpt = self.file(draft_result["deliveries"][0], "lesson.md").read_text(encoding="utf-8")
        self.assertIn("本地字幕摘录", excerpt)
        self.assertNotIn("## 学习目标", excerpt)
        pack, _ = publication_pointers(self.ws.root)
        segment = next(item for item in pack["segments"] if item["cue_ids"])
        ref = dict(segment_id=segment["segment_id"], cue_ids=segment["cue_ids"][:1], frame_ids=[])
        blocks = [
            dict(kind=kind, title=heading, body=body, refs=[ref])
            for kind, heading, body in (
                ("objectives", "学习目标", "认识正交基与内积。"),
                ("concept", "正交与投影", "将信号投影到各个正交基函数，得到展开所需的系数。"),
                ("conclusion", "小结", "给定内积后，可以将几何意义上的正交用于函数展开。"),
                ("practice", "理解检查", "不同正交基函数之间的内积等于零。"),
            )
        ]
        draft = dict(pack_id=pack["pack_id"], blocks=blocks)
        result = self.generate("academic", export="markdown", academic_draft=draft)
        self.assertTrue(result["validation"]["passed"], result)
        markdown = self.file(result["deliveries"][0], "lesson.md").read_text(encoding="utf-8")
        self.assertIn("## 正交与投影", markdown)
        self.assertNotIn("片段 ·", markdown)
        self.assertNotIn("来源 ", markdown)
        document = read_json(self.file(result["deliveries"][0], "document.json"))
        self.assertEqual(document["blocks"][1]["refs"], [ref])
        self.assertEqual(document["authorship"], "editorial_draft")
        blocks[1]["title"] = "1:30 正交与投影"
        rejected = self.generate("academic", export="markdown", academic_draft=draft)
        self.assertFalse(rejected["validation"]["passed"])
        self.assertIn("不得写入时间戳", rejected["validation"]["errors"][0])

    def test_four_deliveries_one_evidence_and_zip_restore(self):
        self.seed()
        result = self.generate(["academic", "dev", "enterprise", "creator"])
        self.assertTrue(result["validation"]["passed"], result["validation"])
        items = {d["audience_preset"]: d for d in result["deliveries"]}
        self.assertEqual(len({d["evidence_release_sha256"] for d in items.values()}), 1)
        self.assertEqual(set(items), {"academic", "dev", "enterprise", "creator"})
        enterprise = items["enterprise"]
        for name in ("enterprise", "creator"):
            self.assertEqual((self.ws.root / items[name]["primary"]).read_bytes(),
                             self.file(items[name], "lesson.md").read_bytes())
            with ZipFile(self.file(items[name], "bundle.zip")) as archive:
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual(set(archive.namelist()), {"manifest.json", *(f["path"] for f in manifest["files"])})
                for member in manifest["files"]:
                    self.assertEqual(digest(archive.read(member["path"])), member["sha256"])
                self.assertIsNotNone(archive.getinfo("evidence/index.json"))
                self.assertFalse(any(str(self.ws.root).encode() in archive.read(file)
                                     for file in ("manifest.json", "evidence/index.json")))
        data = read_json(self.file(enterprise, "quiz.json"))
        catalog = Catalog(publication_pointers(self.ws.root)[0])
        self.assertEqual(read_quiz_csv(self.file(enterprise, "quiz.csv"), data, catalog.validate_refs),
                         data["questions"])
        self.assertTrue(self.file(items["academic"], "lesson.tex").is_file())
        self.assertIn("-2+1=-1", self.file(items["academic"], "lesson.md").read_text(encoding="utf-8"))
        archive = export_zip(self.ws, self.root / "workspace.zip")
        restored = Workspace(self.root / "renamed")
        with ZipFile(archive) as source:
            source.extractall(restored.root)
        self.assertEqual(restored.info()["deliveries"], self.ws.info()["deliveries"])
        self.assertTrue((restored.root / items["creator"]["primary"]).is_file())
        rerun = generate_report(restored, audience_preset="creator", media_mode="off")
        self.assertTrue(rerun["validation"]["passed"], rerun)
        self.assertEqual(rerun["deliveries"][0]["evidence_release_sha256"],
                         items["creator"]["evidence_release_sha256"])

    def test_notebook_cells_run_in_fresh_kernel(self):
        if not all(find_spec(name) for name in ("nbformat", "nbclient", "ipykernel")):
            self.skipTest("nbformat、nbclient 和 ipykernel 用于执行固定夹具")
        import nbformat
        from nbclient import NotebookClient

        self.seed()
        result = self.generate("dev")
        self.assertTrue(result["validation"]["passed"], result)
        entry = result["deliveries"][0]
        book = nbformat.read(self.file(entry, "lesson.ipynb"), as_version=4)
        nbformat.validate(book)
        self.assertEqual(book.nbformat_minor, 5)
        code = [cell for cell in book.cells if cell.cell_type == "code"]
        self.assertEqual(len(code), 2)
        self.assertEqual(code[0].metadata.videotb.depends_on, [])
        self.assertEqual(code[1].metadata.videotb.depends_on, [code[0].id])
        self.assertIn("powershell", "".join(c.source for c in book.cells if c.cell_type == "markdown"))
        self.assertTrue(all(c.outputs == [] and c.execution_count is None for c in code))
        self.assertEqual(book.metadata.videotb.dependencies[0]["source"], "stdlib")

        resources = {"metadata": {"path": str(self.root)}}
        isolated = nbformat.v4.new_notebook(cells=[copy.deepcopy(code[0])])
        NotebookClient(isolated, kernel_name="python3", timeout=30, resources=resources).execute()
        self.assertEqual(isolated.cells[0].outputs[0].text.strip(), "3.0")
        NotebookClient(book, kernel_name="python3", timeout=30, resources=resources).execute()
        self.assertEqual(code[-1].outputs[0].text.strip(), "7.0")
        original = nbformat.read(self.file(entry, "lesson.ipynb"), as_version=4)
        self.assertTrue(all(not c.outputs for c in original.cells if c.cell_type == "code"))

    def test_partial_retry_keeps_success_and_skips_preprocess(self):
        self.seed()

        def fail_once(root, record, *args, **kwargs):
            from videotb.core.delivery_document import DeliveryError
            if record["audience_preset"] == "dev":
                raise DeliveryError("test_failure", "开发稿临时失败")
            return real(root, record, *args, **kwargs)

        from videotb.core.delivery_publication import _generate_one as real
        with patch("videotb.core.delivery_publication._generate_one", side_effect=fail_once):
            result = self.generate(["academic", "dev"])
        self.assertFalse(result["validation"]["passed"])
        self.assertEqual([a["status"] for a in result["delivery_attempts"]], ["published", "failed"])
        pointer = ptrs(self.ws.root)["academic"]
        evidence = publication_pointers(self.ws.root)[0]
        run_id = result["delivery_attempts"][1]["run_id"]
        record = retry_record(self.ws.root, run_id)
        with (patch("videotb.core.report.pkg.build_package", side_effect=AssertionError("preprocess")),
              patch("videotb.core.preprocess.cached_frames", side_effect=AssertionError("frames"))):
            result = retry_delivery(self.ws, record, {})
            separate = self.generate("creator", export="markdown")
        self.assertTrue(result["report"]["validation"]["passed"], result)
        self.assertTrue(separate["validation"]["passed"])
        self.assertEqual(result["report"]["deliveries"][0]["run_id"], run_id)
        self.assertEqual(ptrs(self.ws.root)["academic"], pointer)
        self.assertEqual(publication_pointers(self.ws.root)[0], evidence)
        with self.assertRaises(FileNotFoundError):
            retry_record(self.ws.root, run_id)

    def test_missing_python_and_enterprise_criterion(self):
        result = self.generate(["creator", "dev", "enterprise"])
        self.assertEqual([a.get("code") for a in result["delivery_attempts"]],
                         [None, "no_executable_code", "insufficient_evidence"])
        self.assertTrue(self.generate("dev", export="markdown")["validation"]["passed"])

    def test_sop_requires_a_concrete_action_and_observable_result(self):
        lines = ["我们就可以看到很明显的区别。", "你一个标题文本可能不会出现这种情况。",
                 "点一下绝对定位按钮。", "五角星变成一个绝对定位的元素。"]
        self.srt.write_text("\n\n".join(
            f"{i + 1}\n00:00:{i * 2:02},000 --> 00:00:{i * 2 + 2:02},000\n{text}"
            for i, text in enumerate(lines)
        ) + "\n", encoding="utf-8")
        result = self.generate("enterprise", export="markdown")
        self.assertTrue(result["validation"]["passed"], result)
        document = read_json(self.file(result["deliveries"][0], "document.json"))
        steps = [item for item in document["blocks"] if item["kind"] == "step"]
        self.assertEqual(len(steps), 1)
        self.assertIn("绝对定位按钮", steps[0]["body"])
        self.assertIn("绝对定位的元素", steps[0]["criterion"])
        self.assertEqual(len(steps[0]["refs"]), 2)

    def test_figure_stays_bound_to_old_evidence(self):
        self.seed()
        result = self.generate("dev", llm=ModelFixture(self.ws.root, project=True, figure=True),
                               export="langchain_project")
        self.assertTrue(result["validation"]["passed"], result)
        old = result["deliveries"][0]
        _, manifest, files = snapshot(self.ws.root, old)
        relative = f"deliveries/{old['run_id']}/" + manifest["figures"][0]["path"]
        old_bytes = files[relative][0].read_bytes()
        frame = self.ws.frame_files()[0]
        frame.write_bytes(self.ws.frame_files()[1].read_bytes())
        self.srt.write_text(self.srt.read_text(encoding="utf-8").replace("点击保存", "选择保存"), encoding="utf-8")
        generated = self.generate("creator", srt_path=self.srt, export="markdown")
        self.assertTrue(generated["validation"]["passed"], generated)
        self.assertNotEqual(old["evidence_release_sha256"], generated["deliveries"][0]["evidence_release_sha256"])
        self.assertEqual(snapshot(self.ws.root, old)[2][relative][0].read_bytes(), old_bytes)
        self.assertIn(manifest["figures"][0]["path"], self.file(old, "lesson.md").read_text(encoding="utf-8"))
        destination = self.root / "restored"
        with ZipFile(export_zip(self.ws, self.root / "portable.zip")) as archive:
            archive.extractall(destination)
        restored_entry = find_entry(destination, old["run_id"])
        self.assertEqual(snapshot(destination, restored_entry)[2][relative][0].read_bytes(), old_bytes)
        self.assertEqual(release_snapshot(destination, {"pack_id": old["pack_id"],
            "release_sha256": old["evidence_release_sha256"]})[-1]["pack_id"], old["pack_id"])

    def test_revision_conflict_retention_and_idempotence(self):
        first = self.generate("creator", export="markdown", title="第 1 版")["deliveries"][0]
        same = self.generate("creator", export="markdown", title="第 1 版")["deliveries"][0]
        self.assertEqual(first, same)
        for revision in range(2, RETENTION + 2):
            delivery = self.generate("creator", export="markdown", title=f"第 {revision} 版")["deliveries"][0]
            self.assertEqual(delivery["revision"], revision)
        with self.assertRaises(FileNotFoundError):
            find_entry(self.ws.root, first["run_id"])
        self.assertFalse((self.ws.root / ".videotb" / "delivery_releases" / first["release_sha256"]).exists())
        self.assertFalse((self.ws.root / "deliveries" / first["run_id"]).exists())

        result = self.generate("dev")
        run_id = result["delivery_attempts"][0]["run_id"]
        self.seed()
        self.assertTrue(self.generate("academic", export="markdown", srt_path=self.srt)["validation"]["passed"])
        with self.assertRaises(DeliveryConflict):
            retry_record(self.ws.root, run_id)

    def test_quiz_roundtrip_and_stale_answer(self):
        self.seed()
        result = self.generate("enterprise", export="markdown")
        self.assertTrue(result["validation"]["passed"], result)
        entry = result["deliveries"][0]
        original = read_json(self.file(entry, "quiz.json"))
        catalog = Catalog(publication_pointers(self.ws.root)[0])
        baseline = original["questions"][0]
        for kind, answer in (("single_choice", ["B"]), ("multiple_choice", ["A", "B"])):
            original["questions"].append(dict(**{
                **baseline, "id": kind, "type": kind, "stem": "  =开始，\n有\"引号\"",
                "objective": "'前导单引号", "options": [{"id": "A", "text": "甲"}, {"id": "B", "text": "乙"}],
                "answer": {"option_ids": answer},
            }))
        write_quiz(self.root, original, catalog.validate_refs)
        self.assertEqual(read_quiz_csv(self.root / "quiz.csv", original, catalog.validate_refs), original["questions"])
        self.assertTrue((self.root / "quiz.csv").read_bytes().startswith(b"\xef\xbb\xbf"))
        original["questions"][1]["answer"] = {"option_ids": ["X"]}
        with self.assertRaisesRegex(RuntimeError, "选项"):
            write_quiz(self.root, original, catalog.validate_refs)

    @unittest.skipUnless(shutil.which("xelatex") and shutil.which("pdftotext"), "需 XeLaTeX 和 pdftotext")
    def test_real_chinese_pdf(self):
        import subprocess

        self.seed()
        result = self.generate(["academic", "dev"], pdf=True, title="中文讲义",
                               llm=ModelFixture(self.ws.root, figure=True))
        self.assertTrue(result["validation"]["passed"], result)
        entry, dev = result["deliveries"]
        self.assertEqual(entry["evidence_release_sha256"], dev["evidence_release_sha256"])
        _, manifest, _ = snapshot(self.ws.root, entry)
        photo = manifest["figures"][0]["path"]
        self.assertIn(photo, self.file(entry, "lesson.tex").read_text(encoding="utf-8"))
        self.assertIn(photo, self.file(dev, "lesson.ipynb").read_text(encoding="utf-8"))
        self.assertEqual(self.file(entry, photo).read_bytes(), self.file(dev, photo).read_bytes())
        self.assertGreater(entry["validation"]["pdf_pages"], 0)
        text = subprocess.check_output(["pdftotext", str(self.file(entry, "lesson.pdf")), "-"]).decode("utf-8")
        self.assertIn("中文讲义", text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
