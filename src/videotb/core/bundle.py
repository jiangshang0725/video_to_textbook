"""Portable knowledge bundle built from a single delivery candidate."""
from __future__ import annotations

from .evidence import canonical, digest, file_digest, require
from .publication import _path_key, release_path
from .workspace import _write_zip


def write_bundle(folder, document, catalog, figures, include):
    paths = {name: name.rsplit(".", 1)[-1] for name in include}
    paths.update({figure["path"]: "figure" for figure in figures})
    questions = [q for q in document["questions"] if q["review_state"] in ("source_checked", "approved")]
    references = [ref for item in (*document["blocks"], *questions)
                  for field in ("refs", "output_refs") for ref in item.get(field, [])]
    by_segment = {}
    for ref in references:
        item = by_segment.setdefault(ref["segment_id"], {"cue_ids": {}, "frame_ids": {}})
        item["cue_ids"].update(dict.fromkeys(ref.get("cue_ids", [])))
        item["frame_ids"].update(dict.fromkeys(ref.get("frame_ids", [])))
    segments = []
    for sid, refs in by_segment.items():
        segment = catalog.segments[sid]
        segments.append(dict(segment_id=sid, **segment["start_end_time"],
            cues=[{key: catalog.cues[cid][key] for key in ("cue_id", "start_ms", "end_ms", "asr_raw",
                                                          "transcript_source_id")} for cid in refs["cue_ids"]],
            frames=[{key: catalog.frames[fid][key] for key in ("frame_id", "at_ms", "sha256")}
                    for fid in refs["frame_ids"]]))
    asset_names = {figure["frame_id"]: figure["path"] for figure in figures}
    for segment in segments:
        for frame in segment["frames"]:
            if frame["frame_id"] in asset_names:
                frame["path"] = asset_names[frame["frame_id"]]
    sources = [{**{key: source[key] for key in ("source_id", "kind")},
                "license": source.get("license") or "未确认"} for source in catalog.pack["sources"]]
    index = canonical(dict(pack_id=document["pack_id"], segments=segments, sources=sources))
    members = {}
    files = []
    require(len({_path_key(path) for path in paths}) == len(paths), "知识包成员名称冲突")
    for relative, kind in sorted({**paths, "evidence/index.json": "evidence"}.items()):
        source = index if kind == "evidence" else release_path(folder, relative)
        sha, size = (digest(source), len(source)) if isinstance(source, bytes) else (
            file_digest(source), source.stat().st_size)
        members[relative] = source, sha
        files.append(dict(path=relative, kind=kind, sha256=sha, size=size))
    for figure in figures:
        require(members[figure["path"]][1] == figure["sha256"], "配图摘要不符")
    require("lesson.md" in members, "知识包缺少阅读稿")
    fields = ("run_id", "revision", "audience_preset", "preset_version", "template_hash",
              "pack_id", "evidence_release_sha256")
    manifest = canonical(dict(bundle_version="1.0", **{key: document[key] for key in fields},
                              document_sha256=file_digest(folder / "document.json"),
                              primary="lesson.md", files=files, figures=figures, sources=sources))
    members["manifest.json"] = manifest, digest(manifest)
    _write_zip(folder / "bundle.zip", members)
