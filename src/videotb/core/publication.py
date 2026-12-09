"""Stage workspace changes and publish evidence and reports independently."""
from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import stat
import tempfile
import time
import unicodedata
from contextlib import contextmanager
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from .evidence import (
    ASSETS, CURRENT, PACKAGE, EvidenceError, asset_path, atomic_copy, canonical, check_cancelled,
    digest, file_digest, read_json, replace_file, require, validate_pack,
)
from .workspace import Workspace, safe_join

STATE = ".videotb"
MIRROR = f"{STATE}/mirrored_release"
REPORT_CURRENT = f"{STATE}/report_release.json"
REPORT_MIRROR = f"{STATE}/mirrored_report_release"
REPORT_RELEASES = f"{STATE}/report_releases"
EVIDENCE_RELEASES = f"{PACKAGE}/releases"
EVIDENCE_REMOVALS = f"{STATE}/evidence-removals.json"
HISTORY = f"{STATE}/publication-history.json"
INTENTS = (f"{STATE}/evidence-commit.json", f"{STATE}/report-commit.json")
REFERENCES = f"{STATE}/publication-references"
QUARANTINE = f"{STATE}/publication-gc"
FAILED_REPORT = f"{STATE}/failed-report.json"
RETENTION = 3
PUBLICATIONS = ((CURRENT, MIRROR, EVIDENCE_RELEASES), (REPORT_CURRENT, REPORT_MIRROR, REPORT_RELEASES))
INPUT_DIRS = ("audio", "transcript", "frames")
OUTPUT_DIRS = (PACKAGE, "target_output")
ROOT_MATERIALS = ("materials.md", "rough.md", "rough_slides.md")
ROOT_OUTPUTS = (*ROOT_MATERIALS, "report.md", "report.json")
PROJECTION_FILES = (f"{PACKAGE}/materials.md", f"{PACKAGE}/materials_index.json")
OPTIONAL_REPORT = "target_output/_raw_generation.txt"
MEDIA_SUFFIXES = frozenset(
    ".aac .aif .aiff .avi .flac .flv .m4a .m4v .mka .mkv .mov .mp2 .mp3 .mp4 .mpeg .mpg "
    ".oga .ogg .ogv .opus .ts .wav .webm .wma .wmv .3gp".split()
)
READ_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, EvidenceError)


def _is_report_file(relative: str) -> bool:
    return (relative in ("report.md", "report.json", f"{PACKAGE}/route_result.json")
            or relative.startswith("target_output/"))


def _owns_report_file(relative: str) -> bool:
    from .generation import MANAGED_OUTPUTS, PROJECT_DIR, TARGET_DIR

    return (relative in ("report.md", "report.json", f"{PACKAGE}/route_result.json")
            or relative in {f"{TARGET_DIR}/{name}" for name in MANAGED_OUTPUTS}
            or relative.startswith(f"{TARGET_DIR}/{PROJECT_DIR}/"))


def is_media(relative: str) -> bool:
    return Path(relative).suffix.lower() in MEDIA_SUFFIXES


def release_path(root: Path, relative: str) -> Path:
    parts = relative.split("/")
    require(all(part and part not in (".", "..") and part == part.rstrip(". ")
                and not Path(part).is_reserved() for part in parts)
            and not any(char in relative for char in "\\:\0"), f"unsafe release path {relative}")
    target = root.resolve()
    for part in parts:
        target /= part
        try:
            metadata = target.lstat()
        except FileNotFoundError:
            continue
        reparse = getattr(metadata, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        require(not stat.S_ISLNK(metadata.st_mode) and not reparse, f"unsafe release path {relative}")
    return target


def _path_key(relative: str) -> str:
    return unicodedata.normalize("NFC", relative).casefold()


@contextmanager
def write_lock(root: Path):
    lock_path = root / STATE / "publish.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+b") as stream:
        stream.seek(0)
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 15
            while True:
                try:
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise EvidenceError("工作区发布锁忙") from exc
                    time.sleep(0.05)
            try:
                yield
            finally:
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(stream, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(stream, fcntl.LOCK_UN)


def _pointer(root: Path, relative=CURRENT) -> dict:
    path = root / relative
    return read_json(path) if path.is_file() else {}


def _release(root: Path, pack: dict, releases=EVIDENCE_RELEASES) -> tuple[Path, dict]:
    sha = pack["release_sha256"]
    require(isinstance(sha, str) and re.fullmatch("[0-9a-f]{64}", sha), "invalid release ID")
    folder = release_path(root, f"{releases}/{sha}")
    manifest = release_path(folder, "manifest.json")
    kind = "report" if releases == REPORT_RELEASES else "evidence"
    label = f"{kind} release {sha}"
    require(manifest.is_file() and file_digest(manifest) == sha, f"{label}: invalid manifest.json")
    data = read_json(manifest)
    require(data["pack_id"] == pack["pack_id"], f"{label}: release pack mismatch")
    version = data.get("manifest_version", 1)
    require(type(version) is int and version in (1, 2), f"{label}: unsupported manifest version")
    if version == 2:
        require(data["kind"] == kind and digest(canonical(data)) == sha, f"{label}: invalid manifest.json")
    return folder, data


def _entries(manifest: dict) -> list[dict]:
    return manifest["files"] + (manifest["optional"] if manifest.get("manifest_version") == 2 else [])


def _pack_archive(root: Path, pack_id: str) -> tuple[str, dict]:
    require(isinstance(pack_id, str) and re.fullmatch(r"pack_[0-9a-f]{64}", pack_id), "invalid archive pack ID")
    relative = f"{PACKAGE}/packs/{pack_id}/evidence_pack.json"
    path = release_path(root, relative)
    require(path.is_file(), f"missing evidence archive {relative}")
    pack = read_json(path)
    validate_pack(pack, root)
    require(pack["pack_id"] == pack_id, f"archive pack mismatch {relative}")
    return relative, pack


def _assets(pack: dict):
    for record in (*pack["sources"], *pack["frames"]):
        if relative := record.get("asset_relpath"):
            yield relative, record["sha256"]


def _alias_kind(relative: str) -> str | None:
    directory, _, name = relative.partition("/")
    if not name or "/" in name:
        return None
    if directory == "frames" and name.lower().endswith(".jpg"):
        return "frame"
    if directory == "transcript" and Path(name).suffix.lower() in (".srt", ".vtt", ".json", ".txt"):
        return "text"
    return None


def _pack_aliases(pack: dict, files: dict[str, Path]) -> list[dict]:
    transcripts = {s["asset_relpath"]: s["sha256"] for s in pack["sources"]
                   if s["kind"] in ("text", "subtitle") and s["asset_relpath"]}
    aliases = []
    for relative, path in sorted(files.items()):
        if _alias_kind(relative) == "text":
            sha = file_digest(path)
            asset = f"{ASSETS}/{sha}{path.suffix.lower()}"
            if asset in transcripts:
                aliases.append(dict(path=relative, asset_relpath=asset, sha256=sha))
    for i, frame in enumerate(pack["frames"], 1):
        name = frame.get("compat_name") or f"frame_{i:04d}_{frame['at_ms'] // 1000:06d}s.jpg"
        aliases.append(dict(path=f"frames/{name}", asset_relpath=frame["asset_relpath"], sha256=frame["sha256"]))
    return sorted(aliases, key=lambda entry: entry["path"])


def release_snapshot(root: Path, pointer: dict, *, report=False, migrate_v1=False,
                     prepared: Path | None = None):
    """Validate the frozen members and their content-addressed dependencies."""
    releases = REPORT_RELEASES if report else EVIDENCE_RELEASES
    folder, manifest = _release(prepared or root, pointer, releases)
    label = f"{'report' if report else 'evidence'} release {pointer['release_sha256']}"
    v2 = manifest.get("manifest_version") == 2
    required = {entry["path"] for entry in manifest["files"]}
    if v2:
        if report:
            primary = manifest["primary"]
            require(primary in required or (primary == "target_output/generated_project"
                    and any(rel.startswith(primary + "/") for rel in required)), f"{label}: missing primary {primary}")
            expected = {
                "doc": {f"{PACKAGE}/route_result.json", "target_output/validation_report.json"},
                "structured": {"report.md", "report.json"},
            }
            engine = manifest["engine"]
            require(engine in expected, f"{label}: invalid report engine")
            mandatory = expected[engine]
            require(engine != "structured" or primary == "report.md", f"{label}: invalid primary {primary}")
        else:
            mandatory = set(PROJECTION_FILES)
        require(mandatory <= required, f"{label}: missing required paths {sorted(mandatory - required)}")

    try:
        pack_root = prepared if prepared is not None and not report else root
        archive, pack = _pack_archive(pack_root, pointer["pack_id"])
    except READ_ERRORS as exc:
        raise EvidenceError(f"{label}: {exc}") from exc
    files = {}
    names = set()
    for entry in _entries(manifest):
        rel = entry["path"]
        key = _path_key(rel)
        require(key not in names, f"{label}: duplicate release path {rel}")
        names.add(key)
        if report:
            allowed = _owns_report_file(rel) if v2 else _is_report_file(rel)
            if v2 and rel not in required:
                allowed = rel == OPTIONAL_REPORT
        elif v2:
            allowed = rel in (PROJECTION_FILES if rel in required else ROOT_MATERIALS)
        else:
            allowed = _is_report_file(rel) or rel in (*ROOT_MATERIALS, *PROJECTION_FILES) or (
                rel.partition("/")[0] in (*INPUT_DIRS, PACKAGE) and rel != CURRENT
                and not rel.startswith((f"{PACKAGE}/assets/", f"{PACKAGE}/packs/", f"{PACKAGE}/releases/")))
        require(allowed and (not v2 or not is_media(rel)), f"{label}: invalid release path {rel}")
        source = release_path(folder, rel)
        if rel not in required and not source.exists():
            continue
        if not source.exists() and not v2 and migrate_v1:
            sha = entry["sha256"]
            if not report and re.fullmatch(r"audio/[^/]+\.wav", rel, re.IGNORECASE):
                outputs = {item["output_sha256"] for item in pack["processing"]
                           if item["stage"] == "audio" and item.get("output_sha256")}
                require(re.fullmatch("[0-9a-f]{64}", sha) and (not outputs or sha in outputs),
                        f"{label}: mismatched external audio {rel}")
                continue
            source = _find_v1_file(root, pack, rel, sha) or source
        require(source.is_file() and file_digest(source) == entry["sha256"], f"{label}: corrupt release file {rel}")
        files[rel] = (source, entry["sha256"])

    if not report and pointer.get("schema_version"):
        validate_pack(pointer, allow_newer=True)
    mirrors = dict(files)
    if v2 and not report:
        valid_frames = {(f["asset_relpath"], f["sha256"]) for f in pack["frames"]}
        valid_text = {(s["asset_relpath"], s["sha256"]) for s in pack["sources"]
                      if s["kind"] in ("text", "subtitle")}
        for alias in manifest["aliases"]:
            rel = alias["path"]
            kind = _alias_kind(rel)
            ref = (alias["asset_relpath"], alias["sha256"])
            require(_path_key(rel) not in names and kind
                    and ref in (valid_frames if kind == "frame" else valid_text),
                    f"{label}: invalid release alias {rel}")
            release_path(root, rel)
            names.add(_path_key(rel))
            mirrors[rel] = (asset_path(prepared or root, *ref), ref[1])
    if v2 and report:
        evidence = {"pack_id": pack["pack_id"], "release_sha256": manifest["evidence_release_sha256"]}
        _release(root, evidence)
        if manifest["engine"] == "doc":
            val_path = "target_output/validation_report.json"
            require(read_json(files[val_path][0]).get("passed") is True, f"{label}: failed validation {val_path}")
        else:
            require(isinstance(read_json(files["report.json"][0]), dict), f"{label}: invalid report.json")
        frames = {item["frame_id"]: item for item in pack["frames"]}
        for figure in manifest["figures"]:
            f = frames.get(figure["frame_id"], {})
            require(figure["artifact"] in required and
                    (f.get("asset_relpath"), f.get("sha256")) == (figure["asset_relpath"], figure["sha256"]),
                    f"{label}: invalid report figure {figure}")
        if manifest.get("figure_paths") == "sha256":
            actual = []
            for relative, (source, _) in sorted(files.items()):
                actual.extend(_report_figures(source, relative, pack))
            require(actual == manifest["figures"], f"{label}: report figure references differ from manifest")
            if manifest["engine"] == "structured":
                by_artifact = {name: {item["sha256"] for item in actual if item["artifact"] == name}
                               for name in ("report.md", "report.json")}
                require(by_artifact["report.md"] == by_artifact["report.json"],
                        f"{label}: report.md and report.json figures differ")
    return folder, manifest, files, mirrors, archive, pack


def _find_v1_file(root: Path, pack: dict, relative: str, sha: str) -> Path | None:
    for rel, known_sha in _assets(pack):
        if known_sha == sha:
            return asset_path(root, rel, sha)
    for base in (EVIDENCE_RELEASES, REPORT_RELEASES):
        for folder in sorted(release_path(root, base).glob("*")):
            if re.fullmatch("[0-9a-f]{64}", folder.name):
                candidate = release_path(root, f"{base}/{folder.name}/{relative}")
                if candidate.is_file() and file_digest(candidate) == sha:
                    return candidate
    return None


def _artifact_files(root: Path):
    for name in (*INPUT_DIRS, *OUTPUT_DIRS):
        directory = root / name
        for path in sorted(directory.rglob("*")):
            if path.is_file() and not path.is_symlink():
                relative = path.relative_to(root)
                if name == PACKAGE and len(relative.parts) != 2:
                    continue
                if name == PACKAGE and path.name == "evidence_pack.json":
                    continue
                yield relative
    for name in ROOT_OUTPUTS:
        if (root / name).is_file():
            yield Path(name)


def _sync(root: Path, pack: dict, *, report=False) -> None:
    """Prepare mirror copies without the writer lock, then install by rename."""
    current, marker, _ = PUBLICATIONS[report]
    intent_path = root / INTENTS[report]
    pending = _pointer(root, INTENTS[report])
    if pending and _stamp(pack) == pending["from"]:
        with write_lock(root):
            if _pointer(root, INTENTS[report]) == pending and _stamp(_pointer(root, current)) == pending["from"]:
                _record_orphans(root, pending)
                intent_path.unlink()
        return
    if pending:
        # A second recovery writer may already have replayed and advanced the pointer.
        if _stamp(pack) != pending["to"]:
            require(_stamp(_pointer(root, current)) != _stamp(pack), f"invalid publication intent {current}")
            return
    _, manifest, _, mirrors, _, _ = release_snapshot(root, pack, report=report)
    copies = [(release_path(root, rel), source, sha) for rel, (source, sha) in mirrors.items()]
    v2 = manifest.get("manifest_version") == 2
    if v2:
        legacy = pack if report else _pointer(root, EVIDENCE_REMOVALS)
        removals = (set(pending["remove"]) if pending else
                    set(legacy.get("remove", [])) if legacy.get("release_sha256") == pack["release_sha256"] else set())
    else:
        removals = set(manifest.get("remove", []))
    if v2:
        removals.update(entry["path"] for entry in manifest["optional"])
    targets = []
    for relative in sorted(removals - mirrors.keys()):
        if v2:
            allowed = (_owns_report_file(relative) if report else
                       relative in ROOT_MATERIALS or _alias_kind(relative))
        else:
            allowed = (_is_report_file(relative) if report else
                       relative.partition("/")[0] in ("transcript", "frames", "target_output", PACKAGE))
        # WAVs from old workspaces stay available locally.
        if not v2 and relative.startswith("audio/"):
            continue
        require(allowed, f"unsafe release removal {relative}")
        targets.append(relative)
    with tempfile.TemporaryDirectory(prefix=".mirror-", dir=root / STATE) as tmp:
        prepared = []
        for i, (target, source, sha) in enumerate(copies):
            if not target.is_file() or file_digest(target) != sha:
                copy = Path(tmp) / str(i)
                atomic_copy(copy, source)
                require(file_digest(copy) == sha, f"mirror source changed {source.name}")
                prepared.append((copy, target.relative_to(root.resolve()).as_posix()))
        with write_lock(root):
            if _stamp(_pointer(root, current)) != _stamp(pack) or _pointer(root, INTENTS[report]) != pending:
                return
            for copy, relative in prepared:
                target = release_path(root, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                replace_file(copy, target)
            for relative in targets:
                target = release_path(root, relative)
                target.unlink(missing_ok=True)
                if relative.startswith("target_output/generated_project/"):
                    parent = target.parent
                    while parent != root.resolve() / "target_output":
                        try:
                            parent.rmdir()
                        except OSError:
                            break
                        parent = parent.parent
            if pending:
                _record_success(root, report, pending)
            atomic_copy(root / marker, pack["release_sha256"].encode("ascii"))
            if not report:
                (root / EVIDENCE_REMOVALS).unlink(missing_ok=True)
            if pending:
                intent_path.unlink()


def _needs_sync(root: Path, pointer: dict, marker_name: str) -> bool:
    sha = pointer.get("release_sha256")
    marker = root / marker_name
    if not sha:
        return False
    if not marker.is_file() or marker.read_text(encoding="ascii") != sha:
        return True
    folder, manifest = _release(root, pointer, REPORT_RELEASES if marker_name == REPORT_MIRROR else EVIDENCE_RELEASES)
    return manifest.get("manifest_version") == 2 and any(
        not release_path(folder, entry["path"]).exists() and release_path(root, entry["path"]).exists()
        for entry in manifest["optional"]
    )


def recover(root: Path) -> bool:
    """Explicitly replay writes and retry interrupted maintenance."""
    try:
        _recover_writes(root)
        collect_releases(root)
        return True
    except READ_ERRORS:
        # 损坏/截断/未来格式的指针只影响这个工作区，不能拖垮列表和预览。
        return False


def _recover_writes(root: Path, *, migration=False) -> None:
    (root / STATE).mkdir(parents=True, exist_ok=True)
    if (root / QUARANTINE / "plan.json").is_file():
        _recover_quarantine(root)
    for report, (current, marker, _) in enumerate(PUBLICATIONS):
        pack = _pointer(root, current)
        pending = _pointer(root, INTENTS[report])
        if not report and pack and pack.get("schema_version") != "1.0":
            continue
        if pending or _needs_sync(root, pack, marker):
            if migration and not pending and _release(root, pack, PUBLICATIONS[report][2])[1].get(
                    "manifest_version", 1) == 1:
                continue
            _sync(root, pack, report=bool(report))


def _stamp(pointer: dict) -> dict:
    return {key: pointer[key] for key in ("pack_id", "release_sha256", "publication_revision") if key in pointer}


def _history(root: Path) -> dict:
    return _pointer(root, HISTORY) or {"evidence": [], "report": [], "orphans": [], "trusted": True}


def _record_success(root: Path, report: bool, intent: dict) -> None:
    history = _history(root)
    records = history["report" if report else "evidence"]
    before, after = intent["from"], intent["to"]
    if records and records[-1] == after:
        return
    if before.get("release_sha256"):
        if not records:
            records.append(before)
        elif records[-1] != before:
            history["trusted"] = False
    elif records:
        history["trusted"] = False
    records.append(after)
    atomic_copy(root / HISTORY, canonical(history))


def _record_orphans(root: Path, intent: dict) -> None:
    history = _history(root)
    history["orphans"] = sorted(set(history["orphans"]) | set(intent.get("created", [])))
    atomic_copy(root / HISTORY, canonical(history))


def _managed_gc_path(relative: str) -> bool:
    return bool(re.fullmatch(
        rf"(?:{EVIDENCE_RELEASES}|{REPORT_RELEASES}|{STATE}/delivery_releases)/[0-9a-f]{{64}}"
        rf"|{ASSETS}/[0-9a-f]{{64}}\.(?:jpg|txt|srt|vtt|json)"
        rf"|{PACKAGE}/packs/pack_[0-9a-f]{{64}}|deliveries/[0-9a-f]{{32}}", relative))


def _isolated_path(root, plan, relative):
    require(re.fullmatch("[0-9a-f]{32}", plan["id"]) and _managed_gc_path(relative),
            f"invalid publication GC path {relative}")
    return release_path(root, f"{QUARANTINE}/{plan['id']}/{relative}")


def _recover_quarantine(root: Path) -> None:
    """Roll back a partial move before any writer or collector can proceed."""
    with write_lock(root):
        plan = _pointer(root, f"{QUARANTINE}/plan.json")
        if not plan:
            return
        require(plan["phase"] in ("moving", "ready"), "invalid publication GC plan")
        for relative in plan["paths"]:
            require(_managed_gc_path(relative), f"invalid publication GC path {relative}")
            original = release_path(root, relative)
            isolated = _isolated_path(root, plan, relative)
            if plan["phase"] == "moving" and isolated.exists():
                require(not original.exists(), f"publication GC conflict {relative}")
                original.parent.mkdir(parents=True, exist_ok=True)
                replace_file(isolated, original)
        if plan["phase"] == "moving":
            (root / QUARANTINE / "plan.json").unlink()
    if plan["phase"] == "ready":
        _discard_quarantine(root, plan)


def _discard_quarantine(root: Path, plan: dict) -> None:
    for relative in plan["paths"]:
        isolated = _isolated_path(root, plan, relative)
        try:
            if isolated.is_dir():
                shutil.rmtree(isolated)
            else:
                isolated.unlink(missing_ok=True)
        except FileNotFoundError:
            if isolated.exists():
                raise
    with write_lock(root):
        if _pointer(root, f"{QUARANTINE}/plan.json") == plan:
            (root / QUARANTINE / "plan.json").unlink()


@contextmanager
def pin_releases(root: Path, evidence: dict, report: dict, *, deliveries=()):
    """Register immutable references without acquiring the publication lock."""
    if not evidence.get("release_sha256") and not report.get("release_sha256") and not deliveries:
        yield
        return
    path = release_path(root, f"{REFERENCES}/{uuid4().hex}.json")
    atomic_copy(path, canonical({"evidence": _stamp(evidence), "report": _stamp(report), "deliveries": deliveries,
                                 "pid": os.getpid(), "created_at": time.time()}))
    try:
        gc = _pointer(root, f"{QUARANTINE}/plan.json")
        in_progress = gc.get("paths", []) if gc.get("phase") == "moving" else ()
        for pointer, (_, _, base) in zip((evidence, report), PUBLICATIONS):
            if sha := pointer.get("release_sha256"):
                rel = f"{base}/{sha}"
                require(rel not in in_progress and release_path(root, rel).is_dir(),
                        f"release unavailable, retry {rel}")
        for pointer in deliveries:
            rel = f"{STATE}/delivery_releases/{pointer['release_sha256']}"
            require(rel not in in_progress and release_path(root, rel).is_dir(), "场景发布已过期，请重试")
        yield
    finally:
        path.unlink(missing_ok=True)


def _pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _gc_roots(root: Path):
    from .delivery_publication import gc_references

    pointers = [_stamp(_pointer(root, current)) for current, _, _ in PUBLICATIONS]
    pending = [_pointer(root, relative) for relative in INTENTS]
    pins = []
    now = time.time()
    for path in sorted(release_path(root, REFERENCES).glob("*.json")):
        try:
            pin = read_json(path)
        except FileNotFoundError:
            continue  # An active reader completed while collecting roots.
        pid, created = pin.get("pid"), pin.get("created_at")
        if pid and created and now - float(created) > 60 and not _pid_alive(pid):
            # A reader died without its finally block; don't pin forever.
            path.unlink(missing_ok=True)
            continue
        pins.append(pin)
    return pointers, pending, pins, _pointer(root, FAILED_REPORT), _history(root), gc_references(root)


def _gc_candidates(root: Path, roots) -> list[str]:
    from .delivery_publication import RELEASES, matching_mirror, snapshot as delivery_snapshot

    pointers, pending, pins, failure, history, delivery_roots = roots
    require(history["trusted"] and not any(pending), "publication history incomplete")
    keep = set()
    candidates = set(history["orphans"])
    evidence_refs = [pin["evidence"] for pin in pins]
    report_refs = [pin["report"] for pin in pins]
    delivery_evidence, delivery_keep, delivery_candidates = delivery_roots
    keep.update(delivery_keep)
    candidates.update(delivery_candidates)
    evidence_refs.extend(delivery_evidence)
    for pin in pins:
        for delivery in pin.get("deliveries", []):
            keep.add(f"{RELEASES}/{delivery['release_sha256']}")
            keep.add(f"deliveries/{delivery['run_id']}")
            evidence_refs.append(dict(pack_id=delivery["pack_id"],
                                      release_sha256=delivery["evidence_release_sha256"]))
    if failure:
        evidence_refs.append(failure["evidence"])
    for is_report, (kind, refs) in enumerate((("evidence", evidence_refs), ("report", report_refs))):
        _, marker, base = PUBLICATIONS[is_report]
        records = history[kind]
        pointer = pointers[is_report]
        if sha := pointer.get("release_sha256"):
            require((root / marker).read_text(encoding="ascii") == sha, "release mirror pending")
            require(not records or records[-1] == pointer, "publication history mismatch")
            refs.append(pointer)
        else:
            require(not records, "publication history mismatch")
        distinct = {}
        for i, record in enumerate(records):
            if i:
                require(record["publication_revision"] == records[i - 1]["publication_revision"] + 1,
                        "publication history gap")
            sha = record["release_sha256"]
            candidates.add(f"{base}/{sha}")
        for record in reversed(records):
            distinct.setdefault(record["release_sha256"], record)
        refs.extend(list(distinct.values())[:RETENTION])

    for is_report, refs in ((True, report_refs), (False, evidence_refs)):
        base = PUBLICATIONS[is_report][2]
        for pointer in refs:
            if not pointer:
                continue
            relative = f"{base}/{pointer['release_sha256']}"
            if relative in keep:
                continue
            _, manifest, *_ = release_snapshot(root, pointer, report=is_report)
            if manifest.get("manifest_version") != 2:
                # Migrated v1 releases are known but intentionally not GC'd;
                # skip them without blocking collection of v2 candidates.
                continue
            keep.add(relative)
            if is_report:
                evidence_refs.append(dict(pack_id=pointer["pack_id"],
                                          release_sha256=manifest["evidence_release_sha256"]))

    # Published packs (including their assets) remain permanent. Unrecognized
    # directories and assets are outside the collector's ownership.
    for folder in release_path(root, f"{PACKAGE}/packs").glob("pack_*"):
        archive, pack = _pack_archive(root, folder.name)
        keep.add(archive.rsplit("/", 1)[0])
        keep.update(rel for rel, _ in _assets(pack))
    delivery_mirrors = set()
    for relative in candidates - keep:
        require(_managed_gc_path(relative), f"invalid publication GC candidate {relative}")
        source = release_path(root, relative)
        if source.exists() and relative.startswith(f"{RELEASES}/"):
            manifest = read_json(release_path(source, "manifest.json"))
            keys = ("run_id", "revision", "pack_id", "evidence_release_sha256")
            entry = {**{key: manifest[key] for key in keys}, "release_sha256": source.name}
            _, _, files = delivery_snapshot(root, entry)
            if (mirror := matching_mirror(root, entry, files)) and mirror not in keep:
                delivery_mirrors.add(mirror)
            owned = {*files, "manifest.json"}
            for child in source.rglob("*"):
                rel = child.relative_to(source).as_posix()
                release_path(source, rel)
                require(rel in owned or (child.is_dir() and any(path.startswith(rel + "/") for path in owned)),
                        f"unexpected delivery member {rel}")
        if source.exists() and re.match(rf"(?:{EVIDENCE_RELEASES}|{REPORT_RELEASES})/", relative):
            manifest = read_json(release_path(source, "manifest.json"))
            if manifest.get("manifest_version") != 2:
                continue
            require(digest(canonical(manifest)) == source.name, "unknown release cannot be collected")
            owned = {"manifest.json", *(entry["path"] for entry in _entries(manifest))}
            for child in source.rglob("*"):
                rel = child.relative_to(source).as_posix()
                release_path(source, rel)
                require((child.is_dir() and any(path.startswith(rel + "/") for path in owned))
                        or (child.is_file() and rel in owned), f"unexpected release member {relative}/{rel}")
    return sorted(relative for relative in (candidates - keep) | delivery_mirrors if release_path(root, relative).exists())


def collect_releases(root: Path) -> bool:
    """Collect known unreferenced objects after mirrors complete. Safe to retry."""
    try:
        if (root / QUARANTINE / "plan.json").is_file():
            _recover_quarantine(root)
        roots = _gc_roots(root)
        paths = _gc_candidates(root, roots)
        if not paths:
            return True
        journal = release_path(root, f"{QUARANTINE}/plan.json")
        plan = {"id": uuid4().hex, "phase": "moving", "paths": paths}
        with write_lock(root):
            if journal.exists() or _gc_roots(root) != roots:
                return False
            atomic_copy(journal, canonical(plan))
            if _gc_roots(root) != roots:
                journal.unlink()
                return False
            for relative in paths:
                source = release_path(root, relative)
                target = _isolated_path(root, plan, relative)
                target.parent.mkdir(parents=True, exist_ok=True)
                replace_file(source, target)
            plan["phase"] = "ready"
            atomic_copy(journal, canonical(plan))
        _discard_quarantine(root, plan)
        return True
    except READ_ERRORS:
        return False


def _file_manifest(files: dict[str, Path]) -> list[dict]:
    return [dict(path=rel, sha256=file_digest(src)) for rel, src in sorted(files.items())]


MD_LINK = re.compile(r"(?P<opening>!?\[[^\]\n]*\]\(<?)(?P<path>[^)>\s]+)")
TEX_IMAGE = re.compile(r"(?P<opening>\\includegraphics\*?(?:\[[^\]]*\])?\{)(?P<path>[^{}]+)")


def _figure_ref(frame):
    return {key: frame[key] for key in ("frame_id", "asset_relpath", "sha256")}


def _figure_rewriter(relative, pack, used, *, base=None, strict=True):
    by_name = {}
    by_asset = {}
    for i, frame in enumerate(pack["frames"], 1):
        name = frame.get("compat_name") or f"frame_{i:04d}_{frame['at_ms'] // 1000:06d}s.jpg"
        by_name.setdefault(name, []).append(frame)
        by_asset.setdefault(frame["asset_relpath"], frame)

    def rewrite(match):
        link = match["path"]
        url = urlsplit(link)
        if url.scheme in ("http", "https", "data") or link.startswith("#"):
            return match[0]
        path = unquote(url.path)
        logical = posixpath.normpath(posixpath.join(posixpath.dirname(relative), path))
        frame = by_asset.get(logical)
        evidence_link = logical.startswith(("frames/", ASSETS + "/")) or path.startswith("frames/")
        if evidence_link and frame is None and (logical.startswith("frames/") or path.startswith("frames/")):
            available = by_name.get(posixpath.basename(path), [])
            if len(available) == 1:
                frame = available[0]
        if frame is None:
            image = match["opening"].startswith(("!", "\\includegraphics"))
            require(not strict or not (image or evidence_link), f"unresolved report figure {relative}: {link}")
            return match[0]
        used[frame["frame_id"]] = _figure_ref(frame)
        target = (base + frame["asset_relpath"] if base is not None else
                  posixpath.relpath(frame["asset_relpath"], posixpath.dirname(relative) or "."))
        return match["opening"] + target

    return rewrite, by_name


def _report_figures(path: Path, relative: str, pack: dict, *, write=False) -> list[dict]:
    used = {}
    rewrite, by_name = _figure_rewriter(relative, pack, used)
    if path.suffix.lower() in (".md", ".markdown", ".tex"):
        original = path.read_text(encoding="utf-8")
        updated = (TEX_IMAGE if path.suffix.lower() == ".tex" else MD_LINK).sub(rewrite, original)
        if write and updated != original:
            path.write_text(updated, encoding="utf-8")
    elif path.suffix.lower() == ".ipynb":
        data = json.loads(path.read_text(encoding="utf-8"))
        changed = False
        for cell in data["cells"]:
            if cell.get("cell_type") == "markdown":
                source = cell["source"]
                original = "".join(source)
                updated = MD_LINK.sub(rewrite, original)
                if updated != original:
                    cell["source"] = updated.splitlines(keepends=True) if isinstance(source, list) else updated
                    changed = True
        if write and changed:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    elif relative == "report.json":
        data = json.loads(path.read_text(encoding="utf-8"))
        for chapter in data["chapters"]:
            for figure in chapter.get("figures", []):
                choices = by_name.get(figure["frame"], [])
                require(len(choices) == 1, f"unresolved report figure {relative}: {figure['frame']}")
                ref = _figure_ref(choices[0])
                require(write or all(figure.get(key) == value for key, value in ref.items()),
                        f"unstable report figure {relative}: {figure['frame']}")
                used[ref["frame_id"]] = ref
                figure.update(ref)
        if write:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return [dict(artifact=relative, **ref) for _, ref in sorted(used.items())]


def fix_report_figures(workspace: Workspace, path: Path) -> None:
    pack = workspace.publication.pack
    _report_figures(path, path.relative_to(workspace.root).as_posix(), pack, write=True)


def report_markdown(text: str, relative: str, pack: dict, base=None) -> str:
    rewrite, _ = _figure_rewriter(relative, pack, {}, base=base, strict=base is None)
    return MD_LINK.sub(rewrite, text)


def portable_paths(value, *roots: Path):
    """Strip host paths from presentation JSON while preserving workspace artifacts."""
    if isinstance(value, dict):
        return {key: portable_paths(item, *roots) for key, item in value.items()}
    if isinstance(value, list):
        return [portable_paths(item, *roots) for item in value]
    if isinstance(value, str):
        path = Path(value)
        if path.is_absolute():
            for root in roots:
                if path.is_relative_to(root.resolve()):
                    relative = path.relative_to(root.resolve()).as_posix()
                    return "" if is_media(relative) or relative.startswith(f"{STATE}/") else relative
            return ""
        if PureWindowsPath(value).is_absolute():
            return ""
    return value


def report_status(evidence: dict, report: dict, *, legacy_report=False) -> dict:
    if not report:
        return {"report_pack_id": None, "report_stale": None if legacy_report else False}
    pack_id = report["pack_id"]
    return {"report_pack_id": pack_id,
            "report_stale": pack_id != evidence["pack_id"] if evidence.get("pack_id") else None}


def publication_status(root: Path, *, legacy_report=False) -> dict:
    """Read a stable pair of pointers and isolate damage to either publication."""
    def read(relative):
        try:
            pointer = _pointer(root, relative)
            require(isinstance(pointer, dict), f"invalid publication pointer {relative}")
            return pointer, ""
        except READ_ERRORS as exc:
            return {}, str(exc) or "发布指针损坏或不可读"

    for _ in range(3):
        evidence, evidence_error = read(CURRENT)
        report, report_error = read(REPORT_CURRENT)
        if (evidence, evidence_error) == read(CURRENT) and (report, report_error) == read(REPORT_CURRENT):
            break
    else:
        return {"report_pack_id": None, "report_stale": None, "report_error": "发布指针正在更新"}
    try:
        if evidence.get("release_sha256"):
            release_snapshot(root, evidence)
        elif evidence:
            validate_pack(evidence, root, allow_newer=True)
    except READ_ERRORS as exc:
        evidence, evidence_error = {}, str(exc)
    try:
        if report:
            release_snapshot(root, report, report=True)
    except READ_ERRORS as exc:
        report, report_error = {}, str(exc)
    fields = report_status(evidence, report, legacy_report=legacy_report)
    if report_error:
        fields["report_stale"] = None
    return {**fields, "evidence_error": evidence_error, "report_error": report_error,
            "evidence_pack_id": evidence.get("pack_id")}


def zip_snapshot(workspace: Workspace, *, pointers=None, migrate_v1=False, deliveries=None) -> dict[str, tuple[Path | bytes, str]]:
    """Resolve one immutable publication pair and its portable mirrors."""
    root = workspace.root
    evidence, report = pointers if pointers is not None else publication_pointers(root)
    summary = workspace.manifest()

    members = {}

    def add(relative, source, sha=None):
        require(not is_media(relative), f"media cannot be exported: {relative}")
        sha = sha or (file_digest(source) if isinstance(source, Path) else digest(source))
        if relative in members:
            require(members[relative][1] == sha, f"conflicting ZIP member {relative}")
        members[relative] = source, sha

    def add_pack(archive, pack):
        add(archive, release_path(root, archive))
        for rel, sha in _assets(pack):
            add(rel, asset_path(root, rel, sha), sha)

    def add_release(pointer, snapshot, *, is_report=False, remap_evidence=None):
        folder, manifest, files, mirrors, archive, pack = snapshot
        add_pack(archive, pack)
        prefix = REPORT_RELEASES if is_report else EVIDENCE_RELEASES
        sha = pointer["release_sha256"]
        if not is_report and manifest.get("manifest_version", 1) == 1 and any(
                is_media(entry["path"]) for entry in manifest["files"]):
            # Validate the original v1 first and migrate only the exported copy.
            manifest, projected = _v1_evidence_manifest(pointer, manifest, files, pack)
            manifest_bytes = canonical(manifest)
            sha = digest(manifest_bytes)
            pointer = {**pointer, "release_sha256": sha}
            add(f"{prefix}/{sha}/manifest.json", manifest_bytes, sha)
            files = {rel: files[rel] for rel in projected}
            mirrors = {**files, **{entry["path"]: (asset_path(root, entry["asset_relpath"], entry["sha256"]),
                                                    entry["sha256"]) for entry in manifest["aliases"]},
                       **{rel: entry for rel, entry in mirrors.items() if _is_report_file(rel) and not is_media(rel)}}
        elif remap_evidence:
            manifest = {**manifest, "evidence_release_sha256": remap_evidence}
            manifest_bytes = canonical(manifest)
            sha = digest(manifest_bytes)
            pointer = {**pointer, "release_sha256": sha}
            add(f"{prefix}/{sha}/manifest.json", manifest_bytes, sha)
        else:
            add(f"{prefix}/{sha}/manifest.json", folder / "manifest.json", sha)
        for rel, (path, item_sha) in files.items():
            add(f"{prefix}/{sha}/{rel}", path, item_sha)
        return pointer, mirrors

    mirrors = {}
    current_release_sha = evidence.get("release_sha256")
    if current_release_sha:
        evidence, mirrors = add_release(evidence, release_snapshot(root, evidence, migrate_v1=migrate_v1))
        add(CURRENT, canonical(evidence))
    elif evidence:
        validate_pack(evidence, root, allow_newer=True)
        add(CURRENT, canonical(evidence))
    if report:
        snapshot = release_snapshot(root, report, report=True)
        manifest = snapshot[1]
        remap = None
        if evidence_sha := manifest.get("evidence_release_sha256"):
            if evidence_sha == current_release_sha:
                remap = evidence["release_sha256"] if evidence_sha != evidence["release_sha256"] else None
            elif evidence_sha != evidence.get("release_sha256"):
                dependency = dict(pack_id=report["pack_id"], release_sha256=evidence_sha)
                archived, _ = add_release(dependency, release_snapshot(root, dependency, migrate_v1=migrate_v1))
                remap = archived["release_sha256"] if archived != dependency else None
        report, report_mirrors = add_release(report, snapshot, is_report=True, remap_evidence=remap)
        mirrors.update(report_mirrors)
        add(REPORT_CURRENT, canonical(report))

    from .delivery_publication import RELEASES, _index_path, portable_attempts, ptrs, snapshot as delivery_snapshot

    delivery_indices = ptrs(root) if deliveries is None else deliveries
    for preset, index in delivery_indices.items():
        entry = index["history"][0]
        path, manifest, files = delivery_snapshot(root, entry)
        dependency = dict(pack_id=entry["pack_id"], release_sha256=entry["evidence_release_sha256"])
        if dependency["release_sha256"] != evidence.get("release_sha256"):
            archived, _ = add_release(dependency, release_snapshot(root, dependency, migrate_v1=migrate_v1))
            require(archived == dependency, "请先迁移旧证据，再导出其场景交付")
        prefix = f"{RELEASES}/{entry['release_sha256']}"
        add(f"{prefix}/manifest.json", path, entry["release_sha256"])
        add(_index_path(preset), canonical({"history": [entry]}))
        for relative, (path, sha) in files.items():
            add(f"{prefix}/{relative}", path, sha)
            add(relative, path, sha)
    for relative, data in portable_attempts(root, evidence, delivery_indices):
        add(relative, data)

    if not current_release_sha or not report:
        for rel_path in _artifact_files(root):
            rel = rel_path.as_posix()
            if is_media(rel) or rel.startswith("audio/") or any(
                    p.startswith((".evidence-", ".work-", ".freeze-")) or p == "_ocr" for p in rel_path.parts):
                continue
            legacy_input = not current_release_sha and (
                _alias_kind(rel) or rel in (*PROJECTION_FILES, *ROOT_MATERIALS))
            legacy_report = not report and (rel == "tutorial.md" or _owns_report_file(rel))
            if rel not in mirrors and (legacy_input or legacy_report):
                source = release_path(root, rel)
                mirrors[rel] = source, file_digest(source)
        if not report and (root / "tutorial.md").is_file():
            rel = "tutorial.md"
            source = release_path(root, rel)
            mirrors[rel] = source, file_digest(source)

    for rel, (path, sha) in mirrors.items():
        add(rel, path, sha)
    summary = portable_paths(summary, root)
    report_summary = summary.get("report")
    if isinstance(report_summary, dict) and "raw" in report_summary and OPTIONAL_REPORT not in mirrors:
        report_summary["raw"] = ""
    summary.update(report_status(evidence, report, legacy_report=workspace.has_legacy_report(summary)))
    add("manifest.json", canonical(summary))
    return members


def publication_pointers(root: Path) -> tuple[dict, dict]:
    for _ in range(4):
        pair = _pointer(root), _pointer(root, REPORT_CURRENT)
        if pair == (_pointer(root), _pointer(root, REPORT_CURRENT)):
            return pair
    raise EvidenceError("发布指针正在更新，请重试")


@contextmanager
def open_report(root: Path, sha: str | None = None):
    pointer = _pointer(root, REPORT_CURRENT)
    if sha is not None and pointer.get("release_sha256") != sha:
        require(re.fullmatch("[0-9a-f]{64}", sha), "invalid report release ID")
        manifest = read_json(release_path(root, f"{REPORT_RELEASES}/{sha}/manifest.json"))
        pointer = dict(pack_id=manifest["pack_id"], release_sha256=sha)
    with pin_releases(root, {}, pointer):
        yield release_snapshot(root, pointer, report=True) if pointer else None


def published_file(root: Path, relative: str) -> Path | None:
    """Resolve a compatible logical filename to its current frozen artifact."""
    managed_report = _owns_report_file(relative)
    managed_evidence = relative in (*PROJECTION_FILES, *ROOT_MATERIALS) or _alias_kind(relative)
    if managed_report or managed_evidence:
        pointer = _pointer(root, REPORT_CURRENT if managed_report else CURRENT)
        if pointer.get("release_sha256"):
            _, _, _, mirrors, _, _ = release_snapshot(root, pointer, report=managed_report)
            if relative in mirrors:
                return mirrors[relative][0]
            # Managed output may still have an old mirror during an engine change.
            if managed_report and not relative.startswith("target_output/generated_project/"):
                return None
            if relative in PROJECTION_FILES:
                return None
    path = safe_join(root, relative)
    parts = path.relative_to(root.resolve()).parts
    if parts and parts[0].casefold() in (STATE, "deliveries"):
        return None
    return path if path.is_file() else None


def _v1_evidence_manifest(pointer, manifest, files, pack):
    for relative in PROJECTION_FILES:
        require(relative in files, f"evidence release {pointer['release_sha256']}: corrupt release file {relative}")
    required = sorted(PROJECTION_FILES)
    optional = sorted(rel for rel in ROOT_MATERIALS if rel in files)
    audio = [entry for entry in manifest["files"] if re.fullmatch(r"audio/[^/]+\.wav", entry["path"], re.I)]
    outputs = {item["output_sha256"] for item in pack["processing"]
               if item["stage"] == "audio" and item.get("output_sha256")}
    for entry in audio:
        require(re.fullmatch("[0-9a-f]{64}", entry["sha256"]) and (not outputs or entry["sha256"] in outputs),
                f"evidence release {pointer['release_sha256']}: mismatched external audio {entry['path']}")
    upgraded = dict(manifest_version=2, kind="evidence", pack_id=pack["pack_id"],
                    aliases=_pack_aliases(pack, {rel: path for rel, (path, _) in files.items()}),
                    files=[dict(path=rel, sha256=files[rel][1]) for rel in required],
                    optional=[dict(path=rel, sha256=files[rel][1]) for rel in optional])
    if audio:
        upgraded["external_audio"] = sorted(audio, key=lambda entry: entry["path"])
    return upgraded, {rel: files[rel][0] for rel in required + optional}


def migrate_legacy_release(workspace: Workspace) -> dict:
    """Explicitly upgrade the current v1 evidence release, leaving its bytes intact."""
    with stage_workspace(workspace, migration=True) as publication:
        pointer = publication.previous
        _, manifest = _release(workspace.root, pointer)
        if manifest.get("manifest_version") == 2:
            return pointer
        _, _, files, mirrors, _, pack = release_snapshot(workspace.root, pointer, migrate_v1=True)
        upgraded, projected = _v1_evidence_manifest(pointer, manifest, files, pack)
        for relative, sha in dict(_assets(pack)).items():
            atomic_copy(publication.workspace.root / relative, asset_path(workspace.root, relative, sha))
        for relative, (source, _) in mirrors.items():
            if _owns_report_file(relative) and not (workspace.root / relative).exists():
                atomic_copy(workspace.root / STATE / "legacy-report" / relative, source)
        replaced = {rel for rel in _owned_paths(manifest) if rel in ROOT_MATERIALS or _alias_kind(rel)}
        publication._commit_evidence(dict(pointer), upgraded, projected, replaced)
        return publication.pack


def _owned_paths(manifest: dict) -> set[str]:
    return {entry["path"] for entry in (*_entries(manifest), *manifest.get("aliases", []))}


def _preserve_missing_optional(candidate: dict, prior: dict, folder: Path) -> None:
    if {k: v for k, v in candidate.items() if k != "optional"} != {
        k: v for k, v in prior.items() if k != "optional"
    }:
        return
    present = {entry["path"]: entry for entry in candidate["optional"]}
    for entry in prior["optional"]:
        path = entry["path"]
        if path not in present and not release_path(folder, path).exists():
            present[path] = entry
    candidate["optional"] = [present[rel] for rel in sorted(present)]


class Publication:
    def __init__(self, original: Workspace, stage: Path, previous: dict, previous_report: dict, cancelled):
        self.original = original
        self.root = original.root
        self.workspace = Workspace(stage, publication=self)
        self.previous = previous
        self.previous_report = previous_report
        self.cancelled = cancelled
        self.pack = None
        self.stages = []
        self.frame_info = None
        self.scan_ranges = None
        self.media = None
        self.media_sha = None
        self.media_kind = "video"
        self.duration_ms = None
        self.transcript = None
        self.transcript_origin = None
        self.ocr = {}
        self.local_audio = None
        self.evidence_published = False
        self.maintenance_due = False
        self.failure_recorded = False
        for name in INPUT_DIRS:
            source = self.root / name
            for path in sorted(source.rglob("*")):
                if not path.is_file() or any(part.startswith((".evidence-", ".freeze-"))
                                             for part in path.relative_to(source).parts):
                    continue
                relative = path.relative_to(self.root)
                require(path.resolve() == self.root.resolve() / relative, f"unsafe workspace input {relative}")
                target = stage / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        for name in ("manifest.json", *PROJECTION_FILES, *ROOT_MATERIALS):
            if (self.root / name).is_file():
                target = stage / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(self.root / name, target)
        self.workspace.ensure()

    def staged_path(self, path: Path | None) -> Path | None:
        if path is not None and self.root.resolve() in path.resolve().parents:
            staged = self.workspace.root / path.resolve().relative_to(self.root.resolve())
            if staged.exists():
                return staged
        return path

    def rebase(self, value):
        if isinstance(value, dict):
            return {key: self.rebase(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.rebase(item) for item in value]
        if isinstance(value, (str, Path)):
            candidate = Path(value)
            if candidate == self.workspace.root or self.workspace.root in candidate.parents:
                target = self.root / candidate.relative_to(self.workspace.root)
                return target if isinstance(value, Path) else str(target)
        return value

    def _publish(self, pointer, manifest, files, removed, *, report=False, audio=None):
        current, _, base = PUBLICATIONS[report]
        previous = self.previous_report if report else self.previous
        sha = pointer["release_sha256"]
        release = f"{base}/{sha}"
        replay = sha == previous.get("release_sha256")
        stage = self.workspace.root
        with tempfile.TemporaryDirectory(prefix=".freeze-", dir=stage) as tmp:
            prepared = Path(tmp)
            installs = []
            if not report:
                for relative, digest_value in dict(_assets(pointer)).items():
                    source = asset_path(stage, relative, digest_value)
                    atomic_copy(prepared / relative, source)
                    target = release_path(self.root, relative)
                    if target.exists():
                        asset_path(self.root, relative, digest_value)
                    else:
                        installs.append(relative)
                archive = f"{PACKAGE}/packs/{pointer['pack_id']}"
                archive_file = prepared / archive / "evidence_pack.json"
                atomic_copy(archive_file, canonical(pointer))
                if release_path(self.root, archive).exists():
                    _pack_archive(self.root, pointer["pack_id"])
                else:
                    installs.append(archive)
            folder = release_path(self.root, release)
            if folder.exists():
                release_snapshot(self.root, pointer, report=report)
            else:
                require(not replay, f"missing release {release}")
                installs.append(release)
            for relative, source in files.items():
                atomic_copy(prepared / release / relative, source)
            atomic_copy(prepared / release / "manifest.json", canonical(manifest))
            release_snapshot(self.root, pointer, report=report, prepared=prepared)
            audio_dest = ""
            if audio is not None:
                wav, audio_sha = audio
                audio_dest = f"audio/{wav.name}"
                atomic_copy(prepared / audio_dest, wav)
                require(file_digest(prepared / audio_dest) == audio_sha, f"corrupt local audio {wav.name}")

            with write_lock(self.root):
                self._check_current(report=report)
                check_cancelled(self.cancelled)
                require(_pointer(self.root, f"{QUARANTINE}/plan.json").get("phase") != "moving",
                        "工作区清理待恢复，请重试")
                require(not any(_pointer(self.root, path) for path in INTENTS), "发布镜像待回放，请重试")
                if not report:
                    installs = list(dict.fromkeys([*dict(_assets(pointer)), *installs]))
                if not replay:
                    intent = {"from": _stamp(previous), "to": _stamp(pointer), "remove": removed,
                              "created": [relative for relative in installs
                                          if not release_path(self.root, relative).exists()]}
                    atomic_copy(self.root / INTENTS[report], canonical(intent))
                for relative in installs:
                    target = release_path(self.root, relative)
                    if not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        replace_file(prepared / relative, target)
                # A collector may have moved a previously validated, noncurrent
                # release while this candidate was being prepared.
                if not folder.exists():
                    require(not replay, f"missing release {release}")
                    folder.parent.mkdir(parents=True, exist_ok=True)
                    replace_file(prepared / release, folder)
                if audio_dest:
                    target = release_path(self.root, audio_dest)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    replace_file(prepared / audio_dest, target)
                if not replay:
                    atomic_copy(self.root / current, canonical(pointer))
            if report:
                self.previous_report = pointer
            else:
                self.previous = self.pack = pointer
                self.evidence_published = True
            # Once the pointer moves, the journal owns recovery even if mirroring fails.
            try:
                _sync(self.root, pointer, report=report)
            except READ_ERRORS:
                with write_lock(self.root):
                    if _stamp(_pointer(self.root, current)) == _stamp(pointer) and pending_sync(self.root):
                        self._manifest({"status": "committed_pending_sync"})
                raise
            self.maintenance_due |= not replay

    def commit(self) -> None:
        """Publish the evidence snapshot and materials before generating a report."""
        check_cancelled(self.cancelled)
        stage = self.workspace.root
        if self.media_sha is not None:
            require(file_digest(self.media) == self.media_sha, "处理期间主媒体字节发生变化，请重试")
        require(self.pack is not None, "缺少候选证据包")
        pack = dict(self.pack)
        validate_pack(pack, stage)
        files = {rel: stage / rel for rel in PROJECTION_FILES}
        optional = {rel: stage / rel for rel in ROOT_MATERIALS if (stage / rel).is_file()}
        inputs = {p.relative_to(stage).as_posix(): p for p in self.workspace.transcript_dir.iterdir()
                  if p.is_file()}
        manifest = dict(manifest_version=2, kind="evidence", pack_id=pack["pack_id"],
                        files=_file_manifest(files), optional=_file_manifest(optional),
                        aliases=_pack_aliases(pack, inputs))
        replaced = set()
        if self.previous.get("release_sha256"):
            folder, prior = _release(self.root, self.previous)
            if prior.get("external_audio") and self.previous.get("pack_id") == pack["pack_id"]:
                manifest["external_audio"] = prior["external_audio"]
            replaced.update(rel for rel in _owned_paths(prior) if rel in ROOT_MATERIALS or _alias_kind(rel))
            _preserve_missing_optional(manifest, prior, folder)
        self._commit_evidence(pack, manifest, {**files, **optional}, replaced)

    def _commit_evidence(self, pack, manifest, files, replaced) -> None:
        pack["release_sha256"] = digest(canonical(manifest))
        if pack["release_sha256"] == self.previous.get("release_sha256"):
            pack = self.previous
        else:
            pack["publication_revision"] = self.previous.get("publication_revision", 0) + 1
        self._publish(pack, manifest, files, sorted(replaced - _owned_paths(manifest)), audio=self.local_audio)
        with write_lock(self.root):
            if _stamp(_pointer(self.root)) == _stamp(pack):
                self._manifest()

    def _check_current(self, *, report=True) -> dict:
        current = _pointer(self.root)
        require(_stamp(current) == _stamp(self.previous),
                "证据发布修订冲突，请重试")
        if report:
            require(_pointer(self.root, REPORT_CURRENT) == self.previous_report, "报告发布修订冲突，请重试")
        return current

    def commit_report(self, result: dict) -> None:
        """Publish validated report files against the evidence used to generate them."""
        require(self.evidence_published, "证据尚未发布，不能提交报告")
        stage = self.workspace.root
        kind = result["engine"]
        for relative in ("target_output/validation_report.json", "report.json"):
            artifact = stage / relative
            if artifact.is_file():
                data = portable_paths(json.loads(artifact.read_text(encoding="utf-8")), stage, self.root)
                atomic_copy(artifact, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))
        files = {rel.as_posix(): stage / rel for rel in _artifact_files(stage)
                 if _owns_report_file(rel.as_posix()) and not is_media(rel.as_posix())}
        optional = {OPTIONAL_REPORT: files.pop(OPTIONAL_REPORT)} if OPTIONAL_REPORT in files else {}
        primary = Path(result.get("target") or result["markdown"]).relative_to(stage).as_posix()
        for artifact in result.get("artifacts", []):
            rel = Path(artifact["path"]).relative_to(stage).as_posix()
            require(rel in files or (artifact["kind"] == "project" and any(
                name.startswith(rel + "/") for name in files)), f"missing report deliverable {rel}")
        manifest = dict(manifest_version=2, kind="report", pack_id=self.pack["pack_id"],
                        evidence_release_sha256=self.pack["release_sha256"], engine=kind, primary=primary,
                        figure_paths="sha256",
                        figures=[ref for relative, path in sorted(files.items())
                                 for ref in _report_figures(path, relative, self.pack)],
                        files=_file_manifest(files), optional=_file_manifest(optional))
        replaced = set()
        if self.previous_report.get("release_sha256"):
            prior_folder, prior = _release(self.root, self.previous_report, REPORT_RELEASES)
            replaced.update(_owned_paths(prior))
            _preserve_missing_optional(manifest, prior, prior_folder)
        sha = digest(canonical(manifest))
        pointer = (self.previous_report if sha == self.previous_report.get("release_sha256") else
                   dict(pack_id=self.pack["pack_id"], release_sha256=sha,
                        publication_revision=self.previous_report.get("publication_revision", 0) + 1))
        removed = sorted(rel for rel in replaced - _owned_paths(manifest) if _owns_report_file(rel))
        self._publish(pointer, manifest, {**files, **optional}, removed, report=True)

    def save_manifest(self, *, compare_report=True, **updates) -> None:
        with write_lock(self.root):
            self._check_current(report=compare_report)
            if not compare_report:
                self.previous_report = _pointer(self.root, REPORT_CURRENT)
                updates["report"] = self.original.manifest().get("report", {})
            self._manifest(updates)

    def report_attempt(self, options, errors=None):
        """Keep the most recent failed report's exact evidence projection."""
        if not self.evidence_published:
            return
        fields = (
            "title", "duration", "chunk_sec", "max_segments", "max_chars_per_segment", "frames_per_segment",
            "media_mode", "ocr_engine", "ocr_lang", "vision_frames", "ocr_max_chars", "frame_dedupe",
            "mode", "profile", "workers", "max_tokens", "pdf", "repair",
        )
        record = dict(evidence=_stamp(self.pack), engine=options.get("engine") or "doc",
                      template=options.get("template_id") or "", export=options.get("export") or "auto",
                      params={key: options[key] for key in fields if key in options})
        path = self.root / FAILED_REPORT
        with write_lock(self.root):
            self._check_current()
            if errors is not None:
                if _pointer(self.root, INTENTS[True]):
                    return
                record["errors"] = [_redact_error(str(error)) for error in errors[:12]]
                atomic_copy(path, canonical(record))
                self.failure_recorded = True
            elif prior := _pointer(self.root, FAILED_REPORT):
                if all(prior.get(key) == value for key, value in record.items() if key != "params"):
                    path.unlink(missing_ok=True)

    def _manifest(self, updates=None):
        from .delivery_publication import published

        staged = self.workspace.root / "manifest.json"
        data = self.workspace.manifest()
        data = self.rebase({**data, **(updates or {})})
        if pending_sync(self.root):
            data["status"] = "committed_pending_sync"
        if not data.get("report"):
            if previous := self.original.manifest().get("report"):
                data["report"] = previous
        legacy = self.original.has_legacy_report(data)
        data.update(report_status(self.pack, self.previous_report, legacy_report=legacy))
        data["deliveries"] = published(self.root)
        atomic_copy(self.root / staged.name, json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"))


def _redact_error(text):
    text = re.sub(r"(?:https?://|[A-Za-z]:[\\/]|\\\\|(?<!\S)/)\S+", "[路径已隐藏]", text)
    return re.sub(r"(?i)(?:bearer\s+|sk-|api[_ -]?key\s*[:=]\s*)[\w.\-]+", "***", text)[:1000]


def pending_sync(root: Path) -> bool:
    return any(intent and intent["to"] == _stamp(_pointer(root, current))
               for relative, (current, _, _) in zip(INTENTS, PUBLICATIONS)
               if (intent := _pointer(root, relative)))


@contextmanager
def stage_workspace(ws: Workspace, cancelled=None, *, migration=False):
    """Nested pipeline operations share a candidate and its publication state."""
    if ws.publication is not None:
        yield ws.publication
        return
    check_cancelled(cancelled)
    root = ws.root
    (root / STATE).mkdir(parents=True, exist_ok=True)
    for _ in range(4):
        _recover_writes(root, migration=migration)
        with write_lock(root):
            if any(_pointer(root, path) for path in INTENTS):
                continue
            previous = _pointer(root)
            if previous:
                require(previous.get("schema_version") == "1.0", "该证据包版本只能读取")
            previous_report = _pointer(root, REPORT_CURRENT)
            break
    else:
        raise EvidenceError("发布镜像待回放，请重试")
    with tempfile.TemporaryDirectory(prefix=".work-", dir=root / STATE) as tmp:
        with pin_releases(root, previous, previous_report):
            publication = Publication(ws, Path(tmp), previous, previous_report, cancelled)
            try:
                yield publication
            finally:
                maintenance = publication.maintenance_due
        if maintenance:
            collect_releases(root)
