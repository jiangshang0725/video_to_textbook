from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import unittest
import zipfile
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sample_fixture import create_sample
from videotb import cli
from videotb.config import Settings
from videotb.core import Cancelled, PipelineError
from videotb.core import evidence as ev
from videotb.core.frames import FrameInfo
from videotb.core.materials_package import build_package
from videotb.core.pipeline import _source_video, run
from videotb.core.rough import read_raw_cues
from videotb.core.publication import (
    EVIDENCE_RELEASES, FAILED_REPORT, MIRROR, QUARANTINE, REPORT_CURRENT, REPORT_MIRROR,
    REPORT_RELEASES, collect_releases, stage_workspace,
)
from videotb.core.report import generate_report
from videotb.core.workspace import Workspace, discover, export_zip


class EvidenceTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.ws = Workspace(create_sample(self.root / "sample"))
        self.current = self.ws.root / ev.CURRENT

    def test_baseline_stable_identity_and_schema(self):
        self.assertEqual(ev.hash_record("source", "video", "0" * 64),
                         "5518ede48244cc5b8f8a09073ea0cb6b5c083c6d6cd82e6c402b01265f832519")
        result = build_package(self.ws, media_mode="off", max_segments=4, max_chars_per_segment=200)
        pack = self.ws.evidence_pack()
        self.assertEqual(len(pack["cues"]), 24)
        self.assertEqual(len(pack["frames"]), 6)
        self.assertIsNone(pack["media_duration_ms"])
        self.assertEqual(pack["evidence_coverage"]["subtitle_end_ms"], 120000)
        self.assertTrue(all(len(s["text"]) <= 200 for s in result["index"]["segments"]))
        self.assertEqual(set(result), {"dir", "materials_md", "index_path", "index"})
        again = build_package(self.ws, media_mode="off", max_segments=1, max_chars_per_segment=20)
        self.assertEqual(self.ws.evidence_pack()["pack_id"], pack["pack_id"])
        self.assertEqual(again["index"]["segment_count"], 1)
        self.assertEqual(self.ws.evidence_pack(pack["pack_id"])["publication_revision"], 1)
        ev.validate_pack(pack, self.ws.root)
        exported = self.root / "unpacked"
        with zipfile.ZipFile(export_zip(self.ws)) as archive:
            self.assertFalse(any("audio" in Path(name).parts for name in archive.namelist()))
            archive.extractall(exported)
        reopened = Workspace(exported)
        self.assertIsNotNone(reopened.md_path())
        self.assertEqual(reopened.evidence_pack()["pack_id"], pack["pack_id"])

        mutations = {
            "shape": lambda p: p["frames"][0].pop("ocr_status"),
            "duplicate": lambda p: p["frames"].append(p["frames"][0]),
            "dangling cue": lambda p: p["segments"][0]["cue_ids"].append("cue_" + "1" * 64),
            "out of range": lambda p: p["segments"][0]["start_end_time"].update(end_ms=0),
            "path traversal": lambda p: p["frames"][0].update(asset_relpath="../outside.jpg"),
            "false OCR": lambda p: p["frames"][0].update(ocr_status="ok", ocr_raw="invented"),
        }
        for label, mutate in mutations.items():
            with self.subTest(label=label):
                bad = copy.deepcopy(pack)
                mutate(bad)
                bad["pack_id"] = ev._pack_id(bad)
                with self.assertRaises(ev.EvidenceError):
                    ev.validate_pack(bad, self.ws.root)
        try:
            from jsonschema import Draft7Validator
        except ImportError:
            return
        validator = Draft7Validator(ev._SCHEMA)
        validator.validate(json.loads(ev.canonical(pack)))
        invalid = copy.deepcopy(pack)
        invalid["publication_revision"] = 0
        self.assertFalse(validator.is_valid(invalid))

    def test_cross_page_cue_no_image_and_multiple_same_second_frames(self):
        (self.ws.transcript_dir / "synthetic.srt").write_bytes(
            b"\xef\xbb\xbf1\r\n00:00:10,000 --> 00:00:14,000\r\nEnds here.\r\n\r\n"
            b"2\r\n00:00:12,40 --> 00:00:15,100\r\n  Cross  page\r\nSecond line  \r\n\r\n"
            b"3\r\n00:00:14,000 --> 00:00:15,100\r\nStarts here.\r\n")
        photos = self.ws.frame_files()
        for photo in photos[2:]:
            photo.unlink()
        photos[0].rename(self.ws.frames_dir / "frame_0008_000014s.jpg")
        photos[1].rename(self.ws.frames_dir / "frame_0002_000014s.jpg")
        package = build_package(self.ws, media_mode="off", frame_dedupe=False)
        pack = self.ws.evidence_pack()
        self.assertEqual([(f["at_ms"], f["occurrence"]) for f in pack["frames"]], [(14000, 0), (14000, 1)])
        self.assertEqual(pack["frames"][0]["compat_name"], "frame_0002_000014s.jpg")
        self.assertEqual(pack["frames"][0]["precision_ms"], 1000)
        self.assertIsNone(pack["evidence_coverage"]["frame_scan_ranges"])

        # The original capture clock creates an actual page boundary at 14 seconds.
        with stage_workspace(self.ws) as pub:
            pub.frame_info = {
                p.name: FrameInfo(i, at, p, "fixed", "frame_rate", 40)
                for i, (p, at) in enumerate(zip(pub.workspace.frame_files(), [14.0, 14.96], strict=True), 1)
            }
            build_package(pub.workspace, media_mode="off", frame_dedupe=False)
            pub.commit()
        pack = self.ws.evidence_pack()
        left, right, later = pack["segments"]
        early, cross, start = [c["cue_id"] for c in pack["cues"]]
        self.assertEqual(pack["cues"][1]["asr_raw"], "  Cross  page\nSecond line  ")
        self.assertEqual(pack["cues"][1]["precision_ms"], 10)
        self.assertEqual(left["cue_ids"], [early, cross])
        self.assertEqual(right["cue_ids"], [cross, start])
        self.assertEqual(later["cue_ids"], [cross, start])
        self.assertEqual(left["frame_ids"], [])
        self.assertIsNone(left["keyframe_path"])
        self.assertIsNone(left["ocr_raw"])
        self.assertNotEqual(pack["frames"][0]["frame_id"], pack["frames"][1]["frame_id"])
        self.assertEqual(package["index"]["frame_count"], 2)

    def test_raw_ocr_and_projection_budgets(self):
        raw = [{"text": "  minus -  "}, {"text": "z" * 1500}, {"text": ""}]
        with (
            patch("videotb.core.ocr.available_engines", return_value=["rapidocr"]),
            patch("videotb.core.preprocess.version_of", return_value="fixture/1"),
            patch("videotb.core.ocr.ocr_image", return_value={"ok": True, "raw_lines": raw}) as call,
        ):
            index = build_package(self.ws, media_mode="ocr", ocr_max_chars=65)["index"]
            pack = self.ws.evidence_pack()
            self.assertEqual(pack["frames"][0]["ocr_lines"], raw)
            self.assertEqual(pack["frames"][0]["ocr_raw"], "\n".join(x["text"] for x in raw))
            self.assertTrue(all(len(s["screen_text"]) <= 65 for s in index["segments"]))
            self.assertEqual(call.call_count, 6)
            build_package(self.ws, media_mode="ocr", ocr_max_chars=10)
            self.assertEqual(call.call_count, 6)
            self.assertEqual(self.ws.evidence_pack()["pack_id"], pack["pack_id"])

    def test_only_legacy_index_is_read_only_until_explicit_publish(self):
        ws = Workspace(self.root / "legacy")
        old = ws.root / "ai_input_package" / "materials_index.json"
        old.parent.mkdir(parents=True)
        old.write_text(json.dumps({"title": "Old", "frame_count": 88, "segments": [
            {"segment_id": 1, "start": 1, "end": 2, "text": "truncated", "screen_text": "also truncated",
             "start_text": "00:00:01", "end_text": "00:00:02"},
            {"segment_id": 2, "start": 1, "end": 5, "text": "unplaced",
             "start_text": "00:00:01", "end_text": "00:00:05"},
        ]}), encoding="utf-8")
        contents = old.read_bytes()
        pack = ws.evidence_pack()
        self.assertEqual(pack["completeness"], "legacy_partial")
        self.assertEqual(pack["cues"], [])
        self.assertEqual(pack["frames"], [])
        self.assertIsNone(pack["segments"][0]["asr_raw"])
        self.assertEqual(pack["segments"][0]["legacy_excerpt"]["asr_excerpt"], "truncated")
        self.assertEqual(pack["legacy_unplaced"][0]["asr_excerpt"], "unplaced")
        self.assertEqual(list(ws.root.rglob("*")), [old.parent, old])
        self.assertEqual(old.read_bytes(), contents)
        build_package(ws, media_mode="off")
        self.assertTrue((ws.root / ev.CURRENT).is_file())
        self.assertEqual(ws.evidence_pack()["pack_id"], pack["pack_id"])

    def test_strict_json_version_and_asset_validation(self):
        build_package(self.ws, media_mode="off")
        pack = self.ws.evidence_pack()
        artifact = self.ws.root / pack["frames"][0]["asset_relpath"]
        original = artifact.read_bytes()
        artifact.write_bytes(b"changed")
        with self.assertRaisesRegex(ev.EvidenceError, "digest mismatch"):
            self.ws.evidence_pack()
        artifact.write_bytes(original)

        pack["schema_version"] = "1.2"
        pack["future_optional"] = [1, "数据"]
        pack["pack_id"] = ev._pack_id(pack)
        self.current.write_bytes(ev.canonical(pack))
        self.assertEqual(self.ws.evidence_pack()["future_optional"], [1, "数据"])
        with self.assertRaisesRegex(ev.EvidenceError, "只能读取"):
            build_package(self.ws, media_mode="off")
        self.current.write_bytes(b'{"a": 1, "a": 2}')
        with self.assertRaisesRegex(ev.EvidenceError, "duplicate JSON"):
            self.ws.evidence_pack()

    def test_failed_commit_cancel_and_recovery(self):
        build_package(self.ws, media_mode="off")
        first = self.ws.evidence_pack()
        before = self.current.read_bytes()
        projected = self.ws.root / "ai_input_package" / "materials.md"
        old_projection = projected.read_bytes()
        photo = self.ws.frame_files()[0]
        photo_before = photo.read_bytes()

        real_replace = ev.replace_file

        def deny_pointer(source, target):
            if target == self.current:
                raise PermissionError("injected pointer failure")
            return real_replace(source, target)

        with patch("videotb.core.evidence.replace_file", side_effect=deny_pointer):
            with self.assertRaises(PermissionError):
                build_package(self.ws, media_mode="off", title="New title")
        self.assertEqual(self.current.read_bytes(), before)
        self.assertEqual(projected.read_bytes(), old_projection)
        self.assertEqual(photo.read_bytes(), photo_before)

        canceled = False
        with stage_workspace(self.ws, lambda: canceled) as pub:
            build_package(pub.workspace, media_mode="off", title="Canceled title")
            canceled = True
            with self.assertRaises(Cancelled):
                pub.commit()
        self.assertEqual(self.ws.evidence_pack(), first)

        with patch("videotb.core.publication._sync", side_effect=OSError("interrupted after commit")):
            with self.assertRaises(OSError):
                build_package(self.ws, media_mode="off", title="Committed title")
        self.assertEqual(projected.read_bytes(), old_projection)
        self.assertEqual(self.ws.evidence_pack()["publication_revision"], 2)
        self.ws.recover_publication()
        self.assertIn("Committed title", projected.read_text(encoding="utf-8"))
        self.assertEqual(self.ws.evidence_pack(first["pack_id"]), first)

    def test_two_candidates_compare_base_revision(self):
        with stage_workspace(self.ws) as a, stage_workspace(self.ws) as b:
            build_package(a.workspace, media_mode="off", title="Writer A")
            build_package(b.workspace, media_mode="off", title="Writer B")
            a.commit()
            with self.assertRaisesRegex(ev.EvidenceError, "修订冲突"):
                b.commit()
        persisted = json.loads((self.ws.root / "ai_input_package/materials_index.json").read_bytes())
        self.assertEqual(persisted["title"], "Writer A")

    def _pipeline_fixture(self, stack):
        video = self.root / "clip.mp4"
        video.write_bytes(b"video A")
        ffmpeg = self.root / "fixture-ffmpeg.exe"
        ffmpeg.write_bytes(b"fixture only")
        photos = [p.read_bytes() for p in self.ws.frame_files()]
        subtitle = self.ws.srt_files()[0].read_bytes()
        text = self.ws.txt_files()[0].read_bytes()
        settings = Settings(out=str(self.ws.root), video=str(video), ffmpeg=str(ffmpeg),
                            report_template="lecture_document", report_pdf=False, auto_report=True,
                            report_offline=True, media_mode="ocr", report_export="markdown", device="cpu")
        config = dict(model="small", weights_id="fixture-checkpoint", language="Chinese",
                      device="cpu", precision="fp32", decode={}, hotwords_id=None)

        def audio(source, target, **kwargs):
            target.write_bytes(b"wave bytes " + source.read_bytes())

        def transcribe(path, out, **kw):
            kw["evidence"].update(config)
            (out / "clip.srt").write_bytes(subtitle if path.read_bytes().endswith(b"A") else
                                           subtitle.replace("正交基".encode(), "复数基".encode()))
            output = out / "clip.txt"
            output.write_bytes(text)
            return output

        def frames(_source, out, **kw):
            kw["scan"]["end_ms"] = 120000
            result = []
            for i, data in enumerate(photos, 1):
                at = 20 * (i - 1)
                path = out / f"frame_{i:04d}_{at:06d}s.jpg"
                path.write_bytes(data)
                result.append(FrameInfo(i, float(at), path, "fixed", "frame_rate", 40))
            return result

        stack.enter_context(patch("videotb.core.llm.LLMClient", side_effect=AssertionError("offline test")))
        stack.enter_context(patch("videotb.core.pipeline.probe_video", side_effect=lambda path, *_: {
            "duration": 120.0, "name": path.name, "has_video": True,
        }))
        stack.enter_context(patch("videotb.core.preprocess.version_of", return_value="fixture/1"))
        stack.enter_context(patch("videotb.core.preprocess.asr_configuration", return_value=config))
        stack.enter_context(patch("videotb.core.ocr.available_engines", return_value=["rapidocr"]))
        ocr_calls = stack.enter_context(patch("videotb.core.ocr.ocr_image",
                                              return_value={"ok": True, "raw_lines": [{"text": "板书原文"}]}))
        audio_calls = stack.enter_context(patch("videotb.core.pipeline.extract_audio", side_effect=audio))
        asr_calls = stack.enter_context(patch("videotb.core.pipeline.transcribe", side_effect=transcribe))
        frame_calls = stack.enter_context(patch("videotb.core.pipeline.extract_frames", side_effect=frames))
        return settings, photos, (audio_calls, asr_calls, frame_calls, ocr_calls)

    def test_zip_reopens_and_republishes_without_media_or_cache(self):
        with ExitStack() as stack:
            settings, _, calls = self._pipeline_fixture(stack)
            run(settings, "full")
            evidence = self.ws.evidence_pack()
            report = ev.read_json(self.ws.root / REPORT_CURRENT)
            wav = self.ws.audio_files()[0]
            audio = next(s for s in evidence["processing"] if s["stage"] == "audio")
            asr = next(s for s in evidence["processing"] if s["stage"] == "asr")
            self.assertEqual(audio["output_sha256"], ev.file_digest(wav))
            self.assertEqual(asr["scope"], audio["output_sha256"])
            for base, pointer in ((EVIDENCE_RELEASES, evidence), (REPORT_RELEASES, report)):
                release = self.ws.root / base / pointer["release_sha256"]
                self.assertFalse(list(release.rglob("*.wav")))
                self.assertEqual(ev.read_json(release / "manifest.json")["manifest_version"], 2)
            # A stray media file at the workspace root must also stay local.
            (self.ws.root / "original.webm").write_bytes(b"original bytes")
            target = self.root / "unpacked-with-new-name"
            with zipfile.ZipFile(export_zip(self.ws)) as archive:
                names = archive.namelist()
                self.assertIn(REPORT_CURRENT, names)
                self.assertNotIn(REPORT_MIRROR, names)
                self.assertNotIn(MIRROR, names)
                self.assertFalse(any(name.endswith((".mp4", ".webm", ".wav")) or
                                     name.startswith(".videotb/cache/") for name in names))
                for release_manifest in (name for name in names if name.endswith("/manifest.json")):
                    manifest = json.loads(archive.read(release_manifest))
                    for item in manifest["files"] + manifest["optional"]:
                        member = release_manifest.removesuffix("manifest.json") + item["path"]
                        self.assertEqual(ev.digest(archive.read(member)), item["sha256"])
                archive.extractall(target)
            Path(settings.video).unlink()
            self.ws.root.rename(self.root / "moved-workspace")
            reopened = Workspace(target)
            self.assertTrue(reopened.recover_publication())
            self.assertEqual(reopened.md_path().name, "lesson.md")
            self.assertFalse(reopened.info()["report_stale"])
            self.assertEqual(reopened.evidence_pack(), evidence)
            settings.out = str(target)
            settings.video = ""
            counts = [call.call_count for call in calls]
            for _ in range(2):
                result = run(settings, "report")
                self.assertTrue(result["report"]["validation"]["passed"])
                self.assertEqual(reopened.evidence_pack(), evidence)
                self.assertEqual(ev.read_json(target / REPORT_CURRENT), report)
            self.assertEqual([call.call_count for call in calls], counts)

            settings.title = "异名目录中的新标题"
            run(settings, "report")
            self.assertEqual(reopened.evidence_pack()["pack_id"], evidence["pack_id"])
            self.assertEqual([call.call_count for call in calls], counts)
            self.assertTrue(export_zip(reopened).is_file())

    def test_optional_missing_is_allowed_corrupt_optional_keeps_previous_zip(self):
        options = dict(template_id="lecture_document", media_mode="off", pdf=False)
        generate_report(self.ws, **options)
        pointer = ev.read_json(self.ws.root / REPORT_CURRENT)
        folder = self.ws.root / REPORT_RELEASES / pointer["release_sha256"]
        raw = "target_output/_raw_generation.txt"
        self.assertIn(raw, {entry["path"] for entry in ev.read_json(folder / "manifest.json")["optional"]})
        dest = export_zip(self.ws)
        original = dest.read_bytes()
        (folder / raw).write_bytes(b"corrupt")
        with self.assertRaisesRegex(ev.EvidenceError, r"corrupt release file target_output/_raw_generation\.txt"):
            export_zip(self.ws, dest)
        self.assertEqual(dest.read_bytes(), original)

        (folder / raw).unlink()
        self.assertTrue(self.ws.recover_publication())
        self.assertFalse((self.ws.root / raw).exists())
        dest = export_zip(self.ws, dest)
        with zipfile.ZipFile(dest) as archive:
            self.assertFalse(any(name.endswith(raw) for name in archive.namelist()))
        generate_report(self.ws, **options)
        self.assertEqual(ev.read_json(self.ws.root / REPORT_CURRENT), pointer)

    def test_report_stale_and_export_retains_referenced_evidence(self):
        self.assertIs(self.ws.info()["report_stale"], False)
        (self.ws.root / "report.md").write_text("# 旧稿", encoding="utf-8")
        self.assertIsNone(self.ws.info()["report_stale"])
        generate_report(self.ws, template_id="lecture_document", media_mode="off", pdf=False)
        first = self.ws.evidence_pack()
        self.assertIs(self.ws.manifest()["report_stale"], False)
        build_package(self.ws, title="仅换标题", media_mode="off")
        self.assertIs(self.ws.info()["report_stale"], False)
        subtitle = self.ws.srt_files()[0]
        subtitle.write_bytes(subtitle.read_bytes().replace("正交基".encode(), "复数基".encode()))
        build_package(self.ws, title="新证据", media_mode="off")
        self.assertNotEqual(first["pack_id"], self.ws.evidence_pack()["pack_id"])
        for status in (self.ws.info(), self.ws.manifest()):
            self.assertIs(status["report_stale"], True)
            self.assertEqual(status["report_pack_id"], first["pack_id"])
        with zipfile.ZipFile(export_zip(self.ws)) as archive:
            self.assertIn(f"{EVIDENCE_RELEASES}/{first['release_sha256']}/manifest.json", archive.namelist())
            self.assertIn(f"ai_input_package/packs/{first['pack_id']}/evidence_pack.json", archive.namelist())
            self.assertTrue(json.loads(archive.read("manifest.json"))["report_stale"])

    def test_v1_release_requires_all_files_and_migrates_portable_copy(self):
        build_package(self.ws, media_mode="off")
        pack = self.ws.evidence_pack()
        files = ["ai_input_package/materials.md", "ai_input_package/materials_index.json",
                 *(path.relative_to(self.ws.root).as_posix() for path in self.ws.frame_files() + self.ws.srt_files()
                   + self.ws.txt_files())]
        wav = "audio/fixture.wav"
        (self.ws.root / wav).write_bytes(b"legacy WAV")
        files.append(wav)
        v1 = ev.canonical(dict(pack_id=pack["pack_id"], files=[
            dict(path=rel, sha256=ev.file_digest(self.ws.root / rel)) for rel in sorted(files)
        ]))
        pack["release_sha256"] = ev.digest(v1)
        folder = self.ws.root / EVIDENCE_RELEASES / pack["release_sha256"]
        ev.atomic_copy(folder / "manifest.json", v1)
        for rel in files:
            ev.atomic_copy(folder / rel, self.ws.root / rel)
        ev.atomic_copy(self.current, ev.canonical(pack))
        self.assertTrue(self.ws.recover_publication())
        with zipfile.ZipFile(export_zip(self.ws)) as archive:
            exported = json.loads(archive.read(ev.CURRENT))
            self.assertEqual(exported["pack_id"], pack["pack_id"])
            self.assertNotEqual(exported["release_sha256"], pack["release_sha256"])
            self.assertFalse(any(name.endswith(".wav") for name in archive.namelist()))
        self.assertEqual(self.current.read_bytes(), ev.canonical(pack))
        (folder / wav).unlink()
        (self.ws.root / MIRROR).unlink()
        self.assertFalse(self.ws.recover_publication())
        with self.assertRaisesRegex(ev.EvidenceError, "corrupt release file audio/fixture.wav"):
            export_zip(self.ws)
        with zipfile.ZipFile(export_zip(self.ws, migrate_v1=True)) as archive:
            archive.extractall(self.root / "v1_migrated")
            self.assertNotIn(MIRROR, archive.namelist())
        self.assertFalse((self.ws.root / MIRROR).exists())
        self.assertTrue(Workspace(self.root / "v1_migrated").recover_publication())
        # A required projection is available in the old v2 freeze by digest.
        projection = files[0]
        (folder / projection).unlink()
        self.assertTrue(export_zip(self.ws, migrate_v1=True).is_file())
        for manifest in (self.ws.root / EVIDENCE_RELEASES).glob("*/manifest.json"):
            (manifest.parent / projection).unlink(missing_ok=True)
        with self.assertRaisesRegex(ev.EvidenceError, f"corrupt release file {projection}"):
            self.ws.migrate_publication()
        self.assertFalse((self.ws.root / MIRROR).exists())
        ev.atomic_copy(folder / projection, self.ws.root / projection)
        migrated = self.ws.migrate_publication()
        upgraded = ev.read_json(self.ws.root / EVIDENCE_RELEASES / migrated["release_sha256"] / "manifest.json")
        self.assertEqual(upgraded["external_audio"], [next(
            entry for entry in json.loads(v1)["files"] if entry["path"] == wav)])
        build_package(self.ws, media_mode="off")
        self.assertEqual(self.ws.evidence_pack()["pack_id"], pack["pack_id"])
        self.assertEqual((folder / "manifest.json").read_bytes(), v1)

    def _assert_historical_figure(self, export: str) -> None:
        options = dict(template_id="lecture_document", export=export,
                       media_mode="off", repair=False, pdf=False)
        generate_report(self.ws, title="第一稿", **options)
        report = ev.read_json(self.ws.root / REPORT_CURRENT)
        first = self.ws.evidence_pack()
        report_manifest = ev.read_json(
            self.ws.root / REPORT_RELEASES / report["release_sha256"] / "manifest.json")
        old = next(f for f in first["frames"]
                   if f["frame_id"] == report_manifest["figures"][0]["frame_id"])
        photo = next(p for p in self.ws.frame_files() if p.name == old["compat_name"])
        original = photo.read_bytes()
        old_zip = export_zip(self.ws, self.root / f"historical-{export}.zip")

        photo.write_bytes(original + b"replacement image")
        generate_report(self.ws, title="第二稿", **options)

        dest = self.root / f"historical-{export}"
        artifact = self.ws.materialize_report(report["release_sha256"], dest)
        if export == "tex":
            text = artifact.read_text(encoding="utf-8")
        else:
            notebook = json.loads(artifact.read_text(encoding="utf-8"))
            text = "\n".join("".join(cell.get("source", []))
                             for cell in notebook["cells"] if cell["cell_type"] == "markdown")
        self.assertIn(old["asset_relpath"], text)
        self.assertEqual((dest / old["asset_relpath"]).read_bytes(), original)

        with zipfile.ZipFile(old_zip) as archive:
            self.assertEqual(archive.read(old["asset_relpath"]), original)
            report_rel = artifact.relative_to(dest).as_posix()
            self.assertIn(old["asset_relpath"], archive.read(report_rel).decode("utf-8"))

    def test_tex_historical_report_pins_old_frame(self):
        self._assert_historical_figure("tex")

    def test_notebook_historical_report_pins_old_frame(self):
        self._assert_historical_figure("ipynb")

    def test_history_retains_reports_their_evidence_and_fixed_figures(self):
        options = dict(engine="structured", template_id="course", media_mode="off", pdf=False)
        generate_report(self.ws, title="第一稿", **options)
        first = self.ws.evidence_pack()
        report = ev.read_json(self.ws.root / REPORT_CURRENT)
        photo = self.ws.frame_files()[0]
        original = photo.read_bytes()
        old_asset = next(f["asset_relpath"] for f in first["frames"] if f["compat_name"] == photo.name)
        photo.write_bytes(original + b"replacement image")
        failed = {"passed": False, "errors": ["试稿失败"], "warnings": []}
        with patch("videotb.core.report.validate_output", return_value=failed):
            generate_report(self.ws, title="试稿", media_mode="off", repair=False, pdf=False)
        failed_release = self.ws.root / EVIDENCE_RELEASES / self.ws.evidence_pack()["release_sha256"]
        for i in range(5):
            build_package(self.ws, title=f"新证据 {i}", media_mode="off")
        old_report = self.ws.md_path()
        self.assertIn(old_asset, old_report.read_text(encoding="utf-8"))
        archived_evidence = self.ws.root / EVIDENCE_RELEASES / first["release_sha256"]
        self.assertTrue(archived_evidence.is_dir())
        self.assertTrue(failed_release.is_dir())
        self.assertEqual(len(list(archived_evidence.parent.iterdir())), 5)
        artifact = self.ws.materialize_report(report["release_sha256"], self.root / "historical")
        self.assertIn(old_asset, artifact.read_text(encoding="utf-8"))
        self.assertEqual((artifact.parent / old_asset).read_bytes(), original)
        with zipfile.ZipFile(export_zip(self.ws)) as archive:
            self.assertEqual(archive.read(old_asset), original)
            self.assertIn(old_asset, archive.read("report.md").decode("utf-8"))

        for i in range(4):
            generate_report(self.ws, title=f"报告 {i}", **options)
        latest = ev.read_json(self.ws.root / REPORT_CURRENT)
        generate_report(self.ws, title="报告 3", **options)
        self.assertEqual(ev.read_json(self.ws.root / REPORT_CURRENT), latest)
        self.assertEqual(len(list((self.ws.root / REPORT_RELEASES).iterdir())), 3)
        self.assertFalse(archived_evidence.exists())
        self.assertTrue(failed_release.is_dir())
        self.assertEqual((self.ws.root / old_asset).read_bytes(), original)

    def test_export_pin_and_quarantine_recovery(self):
        build_package(self.ws, title="导出的快照", media_mode="off")
        first = self.ws.evidence_pack()
        folder = self.ws.root / EVIDENCE_RELEASES / first["release_sha256"]
        user_file = self.ws.root / "user.txt"
        user_file.write_bytes(b"user-owned")
        from videotb.core.workspace import _write_zip

        def publish_during_export(dest, members):
            for i in range(4):
                build_package(self.ws, title=f"并发更新 {i}", media_mode="off")
            self.assertTrue(folder.is_dir())
            _write_zip(dest, members)

        with patch("videotb.core.workspace._write_zip", side_effect=publish_during_export):
            archive = export_zip(self.ws)
        with zipfile.ZipFile(archive) as snapshot:
            self.assertEqual(snapshot.read(ev.CURRENT), ev.canonical(first))

        real_replace = os.replace

        def interrupt_after_move(source, target):
            real_replace(source, target)
            if source == folder:
                raise PermissionError("injected interruption after move")

        with patch("videotb.core.publication.replace_file", side_effect=interrupt_after_move):
            self.assertFalse(collect_releases(self.ws.root))
        self.assertFalse(folder.exists())
        self.assertTrue((self.ws.root / QUARANTINE / "plan.json").exists())
        with patch("videotb.core.publication.shutil.rmtree", side_effect=PermissionError("injected busy file")):
            self.assertFalse(collect_releases(self.ws.root))
        self.assertTrue(collect_releases(self.ws.root))
        self.assertTrue(collect_releases(self.ws.root))
        self.assertFalse(folder.exists())
        self.assertEqual(user_file.read_bytes(), b"user-owned")
        self.assertEqual(len(list(folder.parent.iterdir())), 3)

    def test_lock_busy_read_paths_use_frozen_report(self):
        result = generate_report(self.ws, template_id="lecture_document", media_mode="off", pdf=False)
        self.assertTrue(result["validation"]["passed"])
        (self.ws.root / REPORT_MIRROR).unlink()
        Path(result["markdown"]).unlink()
        with patch("videotb.core.publication.write_lock", side_effect=AssertionError("reader requested lock")):
            self.assertFalse(self.ws.info()["report_stale"])
            entry = self.ws.markdown_entry(asset_url="/asset/")
            self.assertEqual(entry[0], "target_output/lesson.md")
            self.assertIn("/asset/ai_input_package/assets/sha256/", entry[2])
            self.assertTrue(export_zip(self.ws).is_file())
        self.assertFalse((self.ws.root / REPORT_MIRROR).exists())
        self.assertTrue(self.ws.recover_publication())

    def test_first_full_report_failure_publishes_evidence_before_generation(self):
        with ExitStack() as stack:
            settings, photos, calls = self._pipeline_fixture(stack)

            def fail_generation(*args, **kwargs):
                pack = self.ws.evidence_pack()
                self.assertEqual(len(pack["frames"]), len(photos))
                self.assertTrue(pack["cues"])
                self.assertEqual(pack["frames"][0]["ocr_raw"], "板书原文")
                self.assertTrue((self.ws.root / "audio/clip.wav").is_file())
                raise PipelineError("模拟模型失败")

            with patch("videotb.core.generation.generate", side_effect=fail_generation):
                result = run(settings, "full")

            self.assertEqual([call.call_count for call in calls], [1, 1, 1, len(photos)])
            self.assertEqual(result["report_skipped"], "模拟模型失败")
            self.assertEqual(result["status"], "error")
            self.assertIn("模拟模型失败", self.ws.manifest()["error"])
            self.assertTrue((self.ws.root / ev.PACKAGE / "materials_index.json").is_file())
            self.assertFalse((self.ws.root / "target_output").exists())
            ev.validate_pack(self.ws.evidence_pack(), self.ws.root)

    def test_failed_report_validation_keeps_previous_report_and_publishes_new_evidence(self):
        with ExitStack() as stack:
            settings, _, _ = self._pipeline_fixture(stack)
            first = run(settings, "full")
            original = self.ws.evidence_pack()
            report_files = [p for p in (self.ws.root / "target_output").rglob("*") if p.is_file()]
            report_files.extend(self.ws.root / name for name in (
                REPORT_CURRENT, f"{ev.PACKAGE}/route_result.json"))
            report_bytes = {p: p.read_bytes() for p in report_files}

            Path(settings.video).write_bytes(b"video B")
            settings.title = "更新后的证据"
            failed = {"passed": False, "errors": ["模拟校验失败"], "warnings": []}
            with patch("videotb.core.report.validate_output", return_value=failed):
                second = run(settings, "full")

            self.assertEqual(second["status"], "error")
            self.assertFalse(second["report"]["validation"]["passed"])
            self.assertEqual(second["report"]["artifacts"], [])
            self.assertIn("模拟校验失败", self.ws.manifest()["error"])
            self.assertEqual(self.ws.manifest()["report"], first["report"])
            updated = self.ws.evidence_pack()
            self.assertNotEqual(updated["pack_id"], original["pack_id"])
            failure = ev.read_json(self.ws.root / FAILED_REPORT)
            self.assertEqual(failure["evidence"]["release_sha256"], updated["release_sha256"])
            self.assertEqual(failure["errors"], ["模拟校验失败"])
            self.assertIn("复数基", updated["cues"][0]["asr_raw"])
            self.assertEqual(updated["frames"][0]["ocr_raw"], "板书原文")
            self.assertEqual({p: p.read_bytes() for p in report_files}, report_bytes)
            index = json.loads((self.ws.root / ev.PACKAGE / "materials_index.json").read_bytes())
            self.assertEqual(index["title"], settings.title)

    def test_first_standalone_report_validation_failure_keeps_evidence(self):
        failed = {"passed": False, "errors": ["模拟校验失败"], "warnings": []}
        with patch("videotb.core.report.validate_output", return_value=failed):
            result = generate_report(self.ws, media_mode="off", repair=False, pdf=False)
        self.assertFalse(result["validation"]["passed"])
        self.assertEqual(result["validation"]["errors"], ["模拟校验失败"])
        self.assertEqual(self.ws.manifest()["status"], "error")
        self.assertTrue(self.current.is_file())
        self.assertFalse((self.ws.root / "target_output").exists())

    def test_cache_hits_change_format_then_invalidate_content(self):
        with ExitStack() as stack:
            settings, photos, calls = self._pipeline_fixture(stack)
            video = Path(settings.video)
            result = run(settings, "full")
            self.assertFalse(result["report_skipped"], result["report_skipped"])
            self.assertTrue(result["report"]["validation"]["passed"], result["report"]["validation"])
            first = self.ws.evidence_pack()
            self.assertEqual([call.call_count for call in calls], [1, 1, 1, 6])
            first_pointer = self.current.read_bytes()
            with patch("videotb.core.preprocess.load_stage", return_value=None), patch(
                    "videotb.core.frames.extract_frames", side_effect=AssertionError("report must reuse frames")):
                self.assertTrue(run(settings, "report")["report"]["validation"]["passed"])
                settings.report_export = "tex"
                self.assertEqual(run(settings, "report")["report"]["export_type"], "tex")
            self.assertEqual(self.current.read_bytes(), first_pointer)
            self.assertEqual([call.call_count for call in calls], [1, 1, 1, 6])

            # E0 reproduced with a different video remembered in the global CLI config.
            other = self.root / "other.mp4"
            other.write_bytes(b"unrelated global default")
            global_settings = Settings.from_dict({**settings.to_dict(), "video": str(other)})
            output = StringIO()
            with (patch.object(cli, "load_settings", return_value=global_settings),
                  patch.object(cli, "save_settings"), redirect_stdout(output),
                  patch("videotb.core.frames.extract_frames",
                        side_effect=AssertionError("CLI report must use the workspace source"))):
                code = cli.main(["run", "--action", "report", "--export", "ipynb",
                                 "--out", str(self.ws.root)])
            self.assertEqual(code, 0, output.getvalue())
            self.assertEqual(self.ws.manifest()["report"]["export_type"], "ipynb")
            self.assertEqual(self.ws.manifest()["video"], str(video))
            self.assertEqual(self.current.read_bytes(), first_pointer)
            self.assertEqual([call.call_count for call in calls], [1, 1, 1, 6])

            settings.report_export = "ipynb"
            self.assertEqual(run(settings, "full")["report"]["export_type"], "ipynb")
            self.assertEqual(self.ws.evidence_pack()["pack_id"], first["pack_id"])
            result = generate_report(self.ws, video=str(video), export="tex", pdf=False, media_mode="ocr",
                                     template_id="lecture_document", chunk_sec=settings.report_chunk_sec)
            self.assertEqual(result["export_type"], "tex")
            self.assertEqual([call.call_count for call in calls], [1, 1, 1, 6])

            unchanged = self.current.read_bytes()
            stat = video.stat()
            video.write_bytes(b"video B")
            os.utime(video, ns=(stat.st_atime_ns, stat.st_mtime_ns))

            def stop_during_frames(source, out, **opts):
                (out / "frame_0001_000000s.jpg").write_bytes(b"partial frame")
                raise Cancelled("injected frame cancellation")

            with patch("videotb.core.pipeline.extract_frames", side_effect=stop_during_frames):
                with self.assertRaises(Cancelled):
                    run(settings, "full")
            self.assertEqual(self.current.read_bytes(), unchanged)
            self.assertEqual(self.ws.evidence_pack()["pack_id"], first["pack_id"])
            self.assertEqual(self.ws.frame_files()[0].read_bytes(), photos[0])

            run(settings, "full")
            self.assertNotEqual(self.ws.evidence_pack()["pack_id"], first["pack_id"])
            self.assertEqual([call.call_count for call in calls], [2, 2, 2, 6])

    def test_report_source_uses_workspace_media(self):
        (self.ws.root / "manifest.json").write_text(
            json.dumps({"video": r"E:\samples\workspace.mp4"}), encoding="utf-8")
        settings = Settings(video=r"E:\samples\form.mp4")
        self.assertEqual(str(_source_video(settings, self.ws, "report")),
                         r"E:\samples\workspace.mp4")

    def test_corrupt_pointer_does_not_break_workspace_listing(self):
        self.current.parent.mkdir(parents=True, exist_ok=True)
        self.current.write_text('{"a":1,"a":2}', encoding="utf-8")
        info = self.ws.info()
        self.assertEqual(info["status"], "unknown")
        self.assertIn("evidence_error", info)
        self.assertIn(self.ws.root.name, [w.name for w in discover(self.ws.root.parent)])

    def test_extreme_subtitle_records_are_normalized(self):
        subtitle = self.ws.transcript_dir / "extreme.srt"
        subtitle.write_text(
            "1\n00:00:00,000 --> 00:00:00,000\nzero\n\n"
            "2\n00:00:10,000 --> 00:00:09,000\nreversed\n\n"
            "3\n00:00:20,000 --> 00:00:20,500\nlast\n",
            encoding="utf-8",
        )
        cues = read_raw_cues(subtitle)
        self.assertEqual(len(cues), 3)
        self.assertTrue(all(cue["start_ms"] < cue["end_ms"] for cue in cues))
        pack = ev.build_pack(self.ws.root, transcript=subtitle,
                             media_duration_ms=20000)
        self.assertTrue(all(c["start_ms"] < c["end_ms"] <= 20000 for c in pack["cues"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
