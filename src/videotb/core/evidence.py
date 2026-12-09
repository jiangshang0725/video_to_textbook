"""Build and verify the original, content-addressed evidence for a workspace."""
from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import tempfile
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from importlib.resources import files
from pathlib import Path

from . import Cancelled, PipelineError
from .rough import read_raw_cues
from .workspace import safe_join

PACKAGE = "ai_input_package"
CURRENT = f"{PACKAGE}/evidence_pack.json"
ASSETS = f"{PACKAGE}/assets/sha256"
VERSION = "videotb-evidence/1"
COMPAT_NAME = re.compile(r"frame_(\d{4,})_(\d{6})s\.jpg")
FRAME_FIELDS = ("at_ms", "precision_ms", "time_source", "occurrence", "capture_reason",
                "asset_relpath", "sha256", "compat_name")
OCR_FIELDS = ("ocr_status", "ocr_backend", "ocr_lines", "ocr_raw", "ocr_error")


class EvidenceError(PipelineError):
    """An evidence candidate or stored pack failed validation."""


def require(condition, message: str) -> None:
    if not condition:
        raise EvidenceError(message)


def canonical(value) -> bytes:
    def encode(obj):
        if isinstance(obj, dict):
            return "{" + ",".join(f"{encode(k)}:{encode(v)}" for k, v in sorted(obj.items())) + "}"
        if isinstance(obj, (list, tuple)):
            return "[" + ",".join(map(encode, obj)) + "]"
        if isinstance(obj, (float, Decimal)):
            number = Decimal(str(obj))
            require(number.is_finite(), "non-finite JSON number")
            if not number:
                return "0"
            value = format(number, "f")
            return value.rstrip("0").rstrip(".") if "." in value else value
        return json.dumps(obj, ensure_ascii=False, allow_nan=False)

    return encode(value).encode("utf-8")


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def file_digest(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def hash_record(tag: str, *values) -> str:
    return digest(canonical([tag, *values]))


def read_json(path: Path, *, bom: bool = False):
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"duplicate JSON key {key!r}")
            result[key] = value
        return result

    def constant(value):
        raise ValueError(f"invalid JSON number {value!r}")

    data = json.loads(path.read_bytes().decode("utf-8-sig" if bom else "utf-8"),
                      parse_float=Decimal, parse_constant=constant, object_pairs_hook=pairs)
    canonical(data)  # Reject Unicode surrogate code points even in unknown fields.
    return data


def replace_file(source: Path, target: Path) -> None:
    for attempt in range(4):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if os.name != "nt" or attempt == 3:
                raise
            time.sleep(0.025 * (attempt + 1))


def atomic_copy(target: Path, source: Path | bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=target.parent, prefix=".evidence-")
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            if isinstance(source, bytes):
                stream.write(source)
            else:
                with source.open("rb") as original:
                    shutil.copyfileobj(original, stream)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def check_cancelled(cancelled) -> None:
    if cancelled is not None and cancelled():
        raise Cancelled("证据处理被取消")


def milliseconds(seconds) -> int:
    value = Decimal(str(seconds))
    if not value.is_finite() or value < 0:
        raise ValueError(f"invalid media time {seconds!r}")
    return int((value * 1000).to_integral_value(rounding=ROUND_HALF_UP))


def stage_record(stage, scope, processor, version, params, inputs, *, status="ok",
                 output=None, requested=None) -> dict:
    input_sha = hash_record("inputs", inputs)
    result = dict(stage=stage, scope=scope, processor=processor, processor_version=version,
                  params=params, inputs=inputs, input_sha256=input_sha,
                  fingerprint=hash_record("stage", stage, scope, processor, version, params, input_sha),
                  status=status, output_sha256=output)
    if requested is not None:
        result["requested"] = requested
    return result


def _pack_id(pack: dict) -> str:
    envelope = {"pack_id", "created_at", "publication_revision", "release_sha256"}
    return "pack_" + hash_record("pack", {k: v for k, v in pack.items() if k not in envelope})


def _preprocess_id(stages: list[dict]) -> str:
    return hash_record("preprocess", [[s["stage"], s["scope"], s["fingerprint"]] for s in stages])


def _interval(start, end) -> dict:
    return dict(start_ms=start, end_ms=end)


def normalize_cues(raw, duration):
    """Keep malformed source cues usable without changing their text."""
    if not duration or int(duration) <= 0:
        return raw
    limit = int(duration)
    for item in raw:
        start = min(max(0, int(item["start_ms"])), limit - 1)
        end = min(max(start + 1, int(item["end_ms"])), limit)
        item["start_ms"], item["end_ms"] = start, end
    return raw


def _ranges(items) -> list[dict]:
    ranges = []
    for start, end in sorted((i["start_ms"], i["end_ms"]) for i in items):
        if ranges and start <= ranges[-1]["end_ms"]:
            ranges[-1]["end_ms"] = max(ranges[-1]["end_ms"], end)
        else:
            ranges.append(_interval(start, end))
    return ranges


def _gaps(items, end) -> list[dict]:
    gaps = []
    cursor = 0
    for item in items:
        if cursor < item["start_ms"]:
            gaps.append(_interval(cursor, item["start_ms"]))
        cursor = item["end_ms"]
    if cursor < end:
        gaps.append(_interval(cursor, end))
    return gaps


def _coverage(duration, cues, frames, scan_ranges, segments=()) -> dict:
    cue_ranges = _ranges(cues)
    subtitle_end = cue_ranges[-1]["end_ms"] if cue_ranges else None
    domain = duration if duration is not None else max(
        [0, subtitle_end or 0, *(f["at_ms"] + 1 for f in frames),
         *(r["end_ms"] for r in scan_ranges or []), *(r["end_ms"] for r in segments)]
    )
    scan = _ranges(scan_ranges) if scan_ranges is not None else None
    return dict(domain_end_ms=domain, subtitle_end_ms=subtitle_end, cue_ranges=cue_ranges,
                subtitle_gaps=_gaps(cue_ranges, domain), frame_scan_ranges=scan,
                frame_scan_gaps=None if scan is None else _gaps(scan, domain))


def segment_record(source_id, method, version, start, end, cues, frames, excerpt=None) -> dict:
    selected = [c for c in cues if c["start_ms"] < end and start < c["end_ms"]]
    images = [f for f in frames if start <= f["at_ms"] < end]
    primary = max(images, key=lambda f: (len((f["ocr_raw"] or "").strip()),
                                         f["at_ms"], f["occurrence"]), default=None)
    primary_id = primary["frame_id"] if primary else None
    members = hash_record("members", [[c["cue_id"], c["asr_raw"]] for c in selected],
                          [[f[k] for k in ("frame_id", "sha256", "ocr_status", "ocr_raw")] for f in images])
    ordinal = excerpt["ordinal"] if excerpt else None
    segment = dict(
        segment_id="seg_" + hash_record("segment", source_id, method, version, start, end,
                                        members, primary_id, ordinal),
        segmentation_method=method, segmentation_version=version, start_end_time=_interval(start, end),
        cue_ids=[c["cue_id"] for c in selected], frame_ids=[f["frame_id"] for f in images],
        primary_frame_id=primary_id, alternate_frame_ids=[f["frame_id"] for f in images if f is not primary],
        keyframe_path=primary["asset_relpath"] if primary else None,
        asr_raw="\n".join(c["asr_raw"] for c in selected) if selected else None,
        ocr_raw=primary["ocr_raw"] if primary else None)
    if excerpt:
        segment["legacy_excerpt"] = excerpt
    return segment


def asset_path(root: Path, relative: str, sha: str) -> Path:
    match = re.fullmatch(rf"{ASSETS}/([0-9a-f]{{64}})\.[a-z0-9]+", relative)
    require(match and match[1] == sha, f"invalid evidence asset path {relative}")
    target = safe_join(root, relative)
    base = root.resolve().joinpath(ASSETS)
    require(target.parent == base and target.is_file(), f"missing or unsafe evidence asset {relative}")
    require(file_digest(target) == sha, f"evidence asset digest mismatch {relative}")
    return target


def _put_asset(root, source, extension, sha) -> str:
    relative = f"{ASSETS}/{sha}.{extension}"
    target = root / relative
    if not target.exists():
        atomic_copy(target, source)
    asset_path(root, relative, sha)
    return relative


def _file_source(root, kind, path) -> dict:
    sha = file_digest(path)
    suffix = path.suffix.lower().lstrip(".")
    media_type = {"srt": "application/x-subrip", "vtt": "text/vtt", "json": "application/json",
                  "txt": "text/plain"}.get(suffix)
    rel = _put_asset(root, path, suffix, sha) if kind in ("subtitle", "text") else None
    return _source(kind, sha, media_type or mimetypes.guess_type(path.name)[0] or
                   "application/octet-stream", rel)


def _source(kind, sha, mime, relative=None) -> dict:
    return dict(source_id="src_" + hash_record("source", kind, sha), kind=kind, media_type=mime,
                sha256=sha, asset_relpath=relative)


def _frame_manifest(frames):
    return [[f["at_ms"], f["occurrence"], f["sha256"]] for f in frames]


def frame_capture(frames) -> list[dict]:
    return [{key: f[key] for key in FRAME_FIELDS if key in f} for f in frames]


def _cue_identity(cue, primary):
    return "cue_" + hash_record("cue", primary, *(cue[k] for k in
                                    ("transcript_source_id", "start_ms", "end_ms", "occurrence")))


def _make_frames(root, inputs):
    counts = Counter()
    records = []
    for item in sorted(inputs, key=lambda f: (f["at_ms"], f["index"], f["path"].name)):
        path = item["path"]
        require(path.resolve().parent == root.resolve() / "frames", f"unsafe frame {path.name}")
        sha = file_digest(path)
        at = item["at_ms"]
        record = dict(at_ms=at, occurrence=counts[at], precision_ms=item["precision_ms"],
                      time_source=item["time_source"], capture_reason=item["reason"],
                      asset_relpath=_put_asset(root, path, "jpg", sha), sha256=sha, **item["ocr"])
        if COMPAT_NAME.fullmatch(path.name):
            record["compat_name"] = path.name
        counts[at] += 1
        records.append(record)
    return records


def timeline_digest(domain, cues, frames):
    return hash_record("timeline", domain, [[c[k] for k in ("cue_id", "start_ms", "end_ms", "asr_raw")]
                                            for c in cues],
                       [[f[k] for k in ("frame_id", "at_ms", "sha256", "ocr_status", "ocr_raw")]
                        for f in frames])


def _finish_pack(primary, duration, coverage, sources, cues, frames, segments, processing, **extra):
    stages = sorted({(s["stage"], s["scope"]): s for s in processing}.values(),
                    key=lambda s: (s["stage"], s["scope"]))
    pack = dict(schema_version="1.0", source_id=primary["source_id"],
                created_at=datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
                producer_version=VERSION, publication_revision=1,
                completeness="legacy_partial" if (primary["kind"] == "legacy_index" or
                              any(f["ocr_status"] == "legacy_partial" for f in frames)) else "native",
                preprocess_fingerprint=_preprocess_id(stages), time_base="media_start_ms",
                media_duration_ms=duration, evidence_coverage=coverage,
                sources=sorted({s["source_id"]: s for s in sources}.values(), key=lambda s: s["source_id"]),
                cues=cues, frames=frames, segments=segments, processing=stages, **extra)
    pack["pack_id"] = _pack_id(pack)
    return pack


def build_pack(root: Path, *, media: Path | None = None, media_kind="video", media_duration_ms=None,
               recorded_media=None,
               transcript: Path | None = None, related=(), origin="provided_subtitle",
               frame_inputs=(), page_starts=(), chunk_ms=180000, segmentation_params=None,
               scan_ranges=None, processing=()) -> dict:
    """Build the original records. The caller can project them with any display budget."""
    frames = _make_frames(root, frame_inputs)
    frame_source = _source("frame_set", digest(canonical(_frame_manifest(frames))), "application/json")
    sources = [_file_source(root, "text" if p.suffix.lower() == ".txt" else "subtitle", p)
               for p in related if p != transcript]
    media_source = _file_source(root, media_kind, media) if media else recorded_media
    transcript_source = (_file_source(root, "text" if transcript.suffix.lower() == ".txt" else "subtitle",
                                      transcript) if transcript else None)
    sources += [s for s in (media_source, transcript_source) if s]
    primary = media_source or transcript_source or (frame_source if frames else None)
    require(primary is not None, "工作区没有可用字幕、媒体或截图")
    if primary is frame_source:
        sources.append(frame_source)
    source_id = primary["source_id"]
    for frame in frames:
        frame["frame_id"] = "frm_" + hash_record("frame", source_id, frame["at_ms"], frame["occurrence"])

    stages = list(processing)
    cues = []
    counts = Counter()
    if transcript_source and transcript_source["kind"] == "subtitle":
        raw = normalize_cues(read_raw_cues(transcript, whisper=origin == "whisper"),
                             media_duration_ms)
        track = transcript_source["source_id"]
        for ordinal, item in enumerate(raw):
            boundary = item["start_ms"], item["end_ms"]
            cue = dict(**item, transcript_source_id=track, ordinal=ordinal,
                       occurrence=counts[boundary], origin=origin)
            cue["cue_id"] = _cue_identity(cue, source_id)
            counts[boundary] += 1
            cues.append(cue)
        sha = transcript_source["sha256"]
        stages.append(stage_record("subtitle", sha, "videotb", "1", {
            "format": transcript.suffix.lower().lstrip("."), "encoding": "utf-8-sig",
            "time_base": "media_start_ms", "origin": origin,
        }, [sha], output=digest(canonical(raw))))

    coverage = _coverage(media_duration_ms, cues, frames, scan_ranges)
    domain = coverage["domain_end_ms"]
    page_starts = sorted(set(page_starts))
    method = "page" if len(page_starts) >= 2 else "time"
    segments = []
    if cues or frames:
        require(all(0 <= p < domain for p in page_starts), "page falls outside media timeline")
        if method == "page":
            first = page_starts[0]
            boundaries = ([0] if any(c["start_ms"] < first for c in cues) else []) + page_starts + [domain]
        else:
            occupied = {f["at_ms"] // chunk_ms for f in frames}
            for cue in cues:
                occupied.update(range(cue["start_ms"] // chunk_ms, (cue["end_ms"] - 1) // chunk_ms + 1))
            boundaries = None
        windows = (zip(boundaries[:-1], boundaries[1:], strict=True) if boundaries is not None else
                   ((i * chunk_ms, min((i + 1) * chunk_ms, domain)) for i in sorted(occupied)))
        segments = [segment_record(source_id, method, "1", start, end, cues, frames) for start, end in windows]
        stages.append(stage_record("segmentation", primary["sha256"], "videotb", "1", {
            **(segmentation_params or {}), "method": method, "window_ms": chunk_ms,
            "primary": "ocr_length/time/occurrence", "version": "1",
        }, [timeline_digest(domain, cues, frames)], output=digest(canonical(segments))))

    pack = _finish_pack(primary, media_duration_ms, coverage, sources, cues, frames, segments, stages)
    validate_pack(pack, root)
    return pack


def import_legacy(index: dict) -> dict:
    """Adapt an index in memory. Its truncated fields remain identifiable as excerpts."""
    def endpoint(value):
        try:
            return milliseconds(value)
        except (ValueError, ArithmeticError):
            return None

    def excerpt_text(value):
        return value if isinstance(value, str) else None

    entries = [
        [i, endpoint(seg.get("start")), endpoint(seg.get("end")),
         excerpt_text(seg.get("text")), excerpt_text(seg.get("screen_text"))]
        for i, seg in enumerate(index.get("segments", [])) if isinstance(seg, dict)
    ]
    sha = digest(canonical(entries))
    primary = _source("legacy_index", sha, "application/json")
    segments, unplaced = [], []
    end_of_previous = 0
    for ordinal, start, end, text, ocr in entries:
        excerpt = dict(completeness="partial", ordinal=ordinal, asr_excerpt=text, ocr_excerpt=ocr)
        if start is not None and end is not None and end_of_previous <= start < end:
            segments.append(segment_record(primary["source_id"], "legacy", "1", start, end, [], [], excerpt))
            end_of_previous = end
        else:
            unplaced.append(excerpt)
    coverage = _coverage(None, [], [], [], [s["start_end_time"] for s in segments])
    stage = stage_record("legacy_import", sha, "videotb", "1", {"policy": "ordered_excerpts"},
                         [sha], output=digest(canonical([entries, unplaced])))
    pack = _finish_pack(primary, None, coverage, [primary], [], [], segments, [stage],
                        legacy_unplaced=unplaced)
    validate_pack(pack)
    return pack


def read_pack(root: Path, pack_id: str | None = None, *, legacy=True) -> dict | None:
    """Load the current or historical evidence. A legacy fallback never writes to disk."""
    if pack_id is not None:
        require(bool(re.fullmatch(r"pack_[0-9a-f]{64}", pack_id)), "invalid pack ID")
    relative = CURRENT if pack_id is None else f"{PACKAGE}/packs/{pack_id}/evidence_pack.json"
    path = safe_join(root, relative)
    if not path.is_file():
        if pack_id is None and legacy:
            index = safe_join(root, f"{PACKAGE}/materials_index.json")
            if index.is_file():
                return import_legacy(read_json(index))
        return None
    try:
        pack = read_json(path)
        validate_pack(pack, root, allow_newer=True)
        require(pack_id is None or pack_id == pack["pack_id"], "pack archive ID mismatch")
        return pack
    except (OSError, ValueError) as exc:
        raise EvidenceError(f"无法读取证据包 {path.name}：{exc}") from exc


_SCHEMA = json.loads(files("videotb").joinpath("schemas/evidence_pack.v1.json").read_text(encoding="utf-8"))
_TYPES = {"object": lambda x: isinstance(x, dict), "array": lambda x: isinstance(x, list),
          "string": lambda x: isinstance(x, str), "boolean": lambda x: isinstance(x, bool),
          "null": lambda x: x is None, "integer": lambda x: type(x) is int,
          "number": lambda x: type(x) in (int, float, Decimal)}


def _shape(value, schema, path="$"):
    """Validate the Draft 7 keywords used by the bundled evidence schema."""
    def ok(test):
        try:
            _shape(value, test, path)
        except EvidenceError:
            return False
        return True

    if "$ref" in schema:
        _shape(value, _SCHEMA["definitions"][schema["$ref"].rsplit("/", 1)[1]], path)
        return
    kinds = schema.get("type")
    if isinstance(kinds, str):
        kinds = [kinds]
    require(not kinds or any(_TYPES[kind](value) for kind in kinds), f"{path}: type")
    require("const" not in schema or canonical(value) == canonical(schema["const"]), f"{path}: const")
    require("enum" not in schema or value in schema["enum"], f"{path}: enum")
    for child in schema.get("allOf", []):
        _shape(value, child, path)
    require("anyOf" not in schema or any(ok(x) for x in schema["anyOf"]), f"{path}: anyOf")
    require("not" not in schema or not ok(schema["not"]), f"{path}: not")
    if "if" in schema:
        _shape(value, schema.get("then" if ok(schema["if"]) else "else", {}), path)
    if isinstance(value, dict):
        require(set(schema.get("required", ())) <= value.keys(), f"{path}: missing required field")
        require(len(value) >= schema.get("minProperties", 0), f"{path}: minProperties")
        for key, child in schema.get("properties", {}).items():
            if key in value:
                _shape(value[key], child, f"{path}.{key}")
    elif isinstance(value, list):
        require(schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", len(value)), f"{path}: array length")
        if schema.get("uniqueItems"):
            require(len({canonical(x) for x in value}) == len(value), f"{path}: duplicate array entry")
        if "items" in schema:
            for i, item in enumerate(value):
                _shape(item, schema["items"], f"{path}[{i}]")
    elif isinstance(value, str):
        require(len(value) >= schema.get("minLength", 0), f"{path}: minLength")
        require("pattern" not in schema or re.search(schema["pattern"], value), f"{path}: pattern")
        if schema.get("format") == "date-time":
            require(bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z", value)),
                    f"{path}: date-time")
            try:
                datetime.fromisoformat(value[:-1] + "+00:00")
            except ValueError as exc:
                raise EvidenceError(f"{path}: date-time") from exc
    elif _TYPES["number"](value):
        require(math.isfinite(value) and schema.get("minimum", value) <= value <= schema.get("maximum", value),
                f"{path}: numeric range")


def _ordered(records, key, label):
    keys = [key(record) for record in records]
    require(keys == sorted(set(keys)), f"{label}: unordered or repeated records")


def validate_pack(pack: dict, root: Path | None = None, *, allow_newer=False) -> None:
    require(isinstance(pack, dict), "evidence pack must be an object")
    version = pack.get("schema_version")
    require(isinstance(version, str) and version.startswith("1."), "未知证据包主版本")
    require(version == "1.0" or (allow_newer and re.fullmatch(r"1\.[1-9]\d*", version)),
            "该证据包小版本只能读取")
    _shape({**pack, "schema_version": "1.0"}, _SCHEMA)
    require(_pack_id(pack) == pack["pack_id"], "pack ID mismatch")
    primary, duration = pack["source_id"], pack["media_duration_ms"]
    sources, cues, frames, segments, stages = (pack[key] for key in
                                               ("sources", "cues", "frames", "segments", "processing"))
    _ordered(sources, lambda s: s["source_id"], "sources")
    _ordered(cues, lambda c: c["ordinal"], "cues")
    _ordered(frames, lambda f: (f["at_ms"], f["occurrence"]), "frames")
    _ordered(segments, lambda s: s["start_end_time"]["start_ms"], "segments")
    _ordered(stages, lambda s: (s["stage"], s["scope"]), "processing")
    _ordered(pack.get("legacy_unplaced", []), lambda s: s["ordinal"], "legacy_unplaced")
    kinds = {}
    for source in sources:
        sha, kind = source["sha256"], source["kind"]
        require(source["source_id"] == _source(kind, sha, "")["source_id"], "source ID mismatch")
        if kind == "frame_set":
            require(sha == digest(canonical(_frame_manifest(frames))), "frame set digest mismatch")
        if root is not None and source["asset_relpath"]:
            asset_path(root, source["asset_relpath"], sha)
        kinds[source["source_id"]] = kind
    require(primary in kinds, "missing primary source")
    require(len({c["transcript_source_id"] for c in cues}) <= 1, "multiple selected subtitle tracks")
    counts = Counter()
    for ordinal, cue in enumerate(cues):
        boundary = cue["start_ms"], cue["end_ms"]
        require(cue["ordinal"] == ordinal and cue["occurrence"] == counts[boundary], "cue ordering mismatch")
        require(kinds.get(cue["transcript_source_id"]) == "subtitle", "unknown subtitle source")
        require(boundary[0] < boundary[1] and (duration is None or boundary[1] <= duration),
                f"subtitle record {ordinal + 1} falls outside media timeline")
        require(cue["cue_id"] == _cue_identity(cue, primary), "cue ID mismatch")
        counts[boundary] += 1

    counts.clear()
    aliases = set()
    for frame in frames:
        at, seq = frame["at_ms"], frame["occurrence"]
        require(seq == counts[at] and (duration is None or at < duration), "invalid capture time or occurrence")
        require(frame["frame_id"] == "frm_" + hash_record("frame", primary, at, seq), "frame ID mismatch")
        if "compat_name" in frame:
            name = frame["compat_name"]
            require(name not in aliases, "repeated compatibility frame alias")
            aliases.add(name)
        if frame["ocr_status"] == "ok":
            lines = [line["text"] for line in frame["ocr_lines"]]
            require(any(text.strip() for text in lines) and frame["ocr_raw"] == "\n".join(lines),
                    "OCR raw text does not match source lines")
        if root is not None:
            asset_path(root, frame["asset_relpath"], frame["sha256"])
        counts[at] += 1

    coverage = pack["evidence_coverage"]
    domain = coverage["domain_end_ms"]
    last = 0
    for seg in segments:
        start, end = (seg["start_end_time"][key] for key in ("start_ms", "end_ms"))
        require(last <= start < end <= domain, "overlapping, zero-length, or out-of-range segment")
        expected = segment_record(primary, seg["segmentation_method"], seg["segmentation_version"],
                                  start, end, cues, frames, seg.get("legacy_excerpt"))
        require(all(seg.get(key) == value for key, value in expected.items()), "segment membership or ID mismatch")
        last = end
    intervals = [s["start_end_time"] for s in segments]
    scan = coverage["frame_scan_ranges"]
    require(scan is None or all(0 <= r["start_ms"] < r["end_ms"] <= domain for r in scan),
            "scan outside evidence domain")
    expected = _coverage(duration, cues, frames, scan, intervals if pack["completeness"] == "legacy_partial" else ())
    require(all(coverage[k] == v for k, v in expected.items()), "evidence coverage mismatch")
    require(all(f["at_ms"] < domain for f in frames), "frame outside evidence domain")
    combined = _ranges(intervals)
    require(all(any(r["start_ms"] <= a and b <= r["end_ms"] for r in combined)
                for a, b in [(c["start_ms"], c["end_ms"]) for c in cues] +
                            [(f["at_ms"], f["at_ms"] + 1) for f in frames]), "unsegmented evidence")
    require(pack["preprocess_fingerprint"] == _preprocess_id(stages), "preprocess fingerprint mismatch")
    for stage in stages:
        expected = stage_record(stage["stage"], stage["scope"], stage["processor"],
                                stage["processor_version"], stage["params"], stage["inputs"])
        require(all(stage[k] == expected[k] for k in ("fingerprint", "input_sha256")), "stage fingerprint mismatch")
        if stage["status"] != "ok":
            continue
        if stage["stage"] == "frames":
            require(stage["scope"] == stage["inputs"][0] and stage["output_sha256"] ==
                    digest(canonical({"captures": frame_capture(frames), "scan_ranges": scan})),
                    "frame capture digest mismatch")
        if stage["stage"] == "subtitle":
            source = next((s for s in sources if s["kind"] == "subtitle" and s["sha256"] == stage["scope"]), None)
            require(source and stage["inputs"] == [source["sha256"]], "missing stage subtitle source")
            raw = [{k: v for k, v in c.items() if k in
                    ("start_ms", "end_ms", "precision_ms", "asr_raw", "suspected_noise", "confidence")}
                   for c in cues if c["transcript_source_id"] == source["source_id"]]
            require(stage["output_sha256"] == digest(canonical(raw)), "subtitle output digest mismatch")
            if root is not None:
                original = asset_path(root, source["asset_relpath"], source["sha256"])
                original_cues = normalize_cues(
                    read_raw_cues(original, whisper=stage["params"].get("origin") == "whisper"),
                    duration,
                )
                require(raw == original_cues, "cues differ from the original subtitle bytes")
        if stage["stage"] == "segmentation":
            require(stage["inputs"][0] == timeline_digest(domain, cues, frames) and
                    stage["output_sha256"] == digest(canonical(segments)), "segmentation digest mismatch")
        if stage["stage"] == "ocr":
            matches = [f for f in frames if f["sha256"] == stage["scope"]]
            require(matches and all(digest(canonical({k: f[k] for k in OCR_FIELDS})) == stage["output_sha256"]
                                    for f in matches), "OCR output digest mismatch")
