"""Independent, content-addressed publication for audience deliveries."""
from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from uuid import uuid4

from .evidence import atomic_copy, canonical, check_cancelled, digest, file_digest, read_json, replace_file, require
from .presets import PRESET_IDS, DeliveryPlan, check_export_capabilities, resolve_presets
from .publication import (
    READ_ERRORS, RETENTION, _path_key, _pointer, _redact_error, _stamp, is_media, pin_releases,
    publication_pointers, release_path, release_snapshot, write_lock,
)
from .workspace import Workspace

RELEASES = ".videotb/delivery_releases"
POINTERS = ".videotb/deliveries"
ATTEMPTS = ".videotb/delivery_attempts"
RUN = re.compile("[0-9a-f]{32}")
SHA = re.compile("[0-9a-f]{64}")
CONTROL_FILES = ("document.json", "route_result.json", "validation_report.json")


class DeliveryConflict(RuntimeError):
    pass


def _index_path(preset):
    require(preset in PRESET_IDS, "未知场景")
    return f"{POINTERS}/{preset}.json"


def _evidence(entry):
    return dict(pack_id=entry["pack_id"], release_sha256=entry["evidence_release_sha256"])


def _logical(entry, relative):
    return f"deliveries/{entry['run_id']}/{relative}"


def _folder(root, entry):
    sha = entry["release_sha256"]
    require(SHA.fullmatch(sha) and RUN.fullmatch(entry["run_id"]), "交付标识无效")
    return release_path(root, f"{RELEASES}/{sha}")


def ptrs(root):
    return {preset: pointer for preset in PRESET_IDS if (pointer := _pointer(root, _index_path(preset)))}


def snapshot(root, entry, *, verify=True):
    folder = _folder(root, entry)
    path = release_path(folder, "manifest.json")
    manifest = read_json(path)
    require(file_digest(path) == entry["release_sha256"] and manifest.get("kind") == "delivery"
            and manifest.get("manifest_version") == 1, "交付清单摘要或版本无效")
    for key in ("run_id", "revision", "pack_id", "evidence_release_sha256"):
        require(manifest[key] == entry[key], "交付指针与清单不一致")
    prefix = _logical(entry, "")
    files, names = {}, set()
    for member in manifest["files"]:
        relative = member["path"]
        key = _path_key(relative)
        require(relative.startswith(prefix) and not is_media(relative) and key not in names,
                "交付文件路径无效")
        source = release_path(folder, relative)
        sha = member["sha256"]
        if verify:
            require(source.is_file() and file_digest(source) == sha, f"交付文件摘要不符：{relative}")
        names.add(key)
        files[relative] = (source, sha)
    require(all(_logical(entry, name) in files for name in CONTROL_FILES), "交付缺少必备清单")
    primary = manifest["primary"]
    require(primary in files or (primary == prefix + "generated_project/"
            and any(name.startswith(primary) for name in files)), "交付主件缺失")
    return path, manifest, files


def published(root):
    summaries = []
    for preset in PRESET_IDS:
        try:
            pointer = _pointer(root, _index_path(preset))
            if pointer:
                entry = pointer["history"][0]
                _, manifest, _ = snapshot(root, entry, verify=False)
                require(manifest["audience_preset"] == preset, "交付场景不一致")
                summaries.append(_summary(entry, manifest))
        except READ_ERRORS:
            continue
    return summaries


def _summary(entry, manifest):
    return {**entry, **{key: manifest[key] for key in ("audience_preset", "preset_version", "template_id",
            "template_hash", "primary", "artifacts", "validation")}}


def _attempt_path(run_id):
    require(isinstance(run_id, str) and RUN.fullmatch(run_id), "无效的交付 run ID")
    return f"{ATTEMPTS}/{run_id}.json"


def _retained(pointers):
    return [entry for pointer in pointers.values() for entry in pointer["history"][:RETENTION]]


def retained(root):
    return _retained(ptrs(root))


def gc_references(root):
    pointers = ptrs(root)
    kept = _retained(pointers)
    candidates = {f"{RELEASES}/{path.name}" for path in release_path(root, RELEASES).iterdir()
                  if SHA.fullmatch(path.name)} if (root / RELEASES).is_dir() else set()
    kept_paths = {path for entry in kept for path in (
        f"{RELEASES}/{entry['release_sha256']}", _logical(entry, "").rstrip("/"))}
    failures = []
    for path in sorted(release_path(root, ATTEMPTS).glob("*.json")):
        try:
            failures.append(read_json(path)["evidence"])
        except FileNotFoundError:
            continue
    return [_evidence(entry) for entry in kept] + failures, kept_paths, candidates


def matching_mirror(root, entry, files):
    """Return the mirror path only when it is entirely owned by this release."""
    root = root.resolve()
    relative = _logical(entry, "").rstrip("/")
    folder = release_path(root, relative)
    if not folder.is_dir():
        return None
    members = set(files)
    for path in folder.rglob("*"):
        name = path.relative_to(root).as_posix()
        release_path(root, name)
        if path.is_dir() and any(member.startswith(name + "/") for member in files):
            continue
        if not path.is_file() or name not in members or file_digest(path) != files[name][1]:
            return None
        members.remove(name)
    return relative if not members else None


def _commit(root, stage, entry, manifest, base, evidence, cancelled):
    data = canonical(manifest)
    entry = {**entry, "release_sha256": digest(data)}
    atomic_copy(stage / "manifest.json", data)
    target = _folder(root, entry)
    pointer_path = _index_path(manifest["audience_preset"])
    mirror = stage.parent / "mirror"
    relative = _logical(entry, "").rstrip("/")
    shutil.copytree(stage / relative, mirror)
    with write_lock(root):
        check_cancelled(cancelled)
        _check_base(root, pointer_path, evidence, base)
        state = _pointer(root, pointer_path)
        if base and not (root / _attempt_path(entry["run_id"])).exists():
            _, prior, _ = snapshot(root, base, verify=False)
            if prior.get("content_key") == manifest["content_key"]:
                _, _, files = snapshot(root, base)
                if matching_mirror(root, base, files):
                    return _summary(base, prior)
        if target.exists():
            snapshot(root, entry)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_file(stage, target)
        dest = release_path(root, relative)
        if dest.exists():
            require(matching_mirror(root, entry, snapshot(root, entry)[2]), "场景目录已存在且内容不同，无法发布")
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            replace_file(mirror, dest)
        history = [item for item in state.get("history", []) if item != entry]
        atomic_copy(root / pointer_path, canonical({"history": [entry, *history]}))
    return _summary(entry, manifest)


def _check_base(root, path, evidence, base):
    current, _ = publication_pointers(root)
    if _stamp(current) != _stamp(evidence):
        raise DeliveryConflict("证据发布修订冲突，请用当前证据新建任务")
    head = _pointer(root, path).get("history", [{}])[0]
    if head != base:
        raise DeliveryConflict("场景发布修订冲突，请重新提交")


def _failed(root, record, status, code, message, *, draft=None):
    attempt = {**record, "status": status, "code": code, "error": _redact_error(message[:1000])}
    if draft is not None:
        attempt["draft"] = draft
    if status == "failed" and code != "revision_conflict":
        with write_lock(root):
            # A second process may have retried and published this same run already.
            active = _pointer(root, _index_path(record["audience_preset"])).get("history", [])
            if not any(item["run_id"] == record["run_id"] for item in active):
                atomic_copy(root / _attempt_path(record["run_id"]), canonical(attempt))
    return _public_attempt(attempt)


def _public_attempt(record):
    keys = ("run_id", "audience_preset", "status", "code", "error")
    return {key: record[key] for key in keys if key in record}


def _generate_one(root, record, catalog, options):
    from .bundle import write_bundle
    from .delivery_document import DeliveryError, build_document
    from .delivery_render import render_delivery
    from .quiz_export import write_quiz

    plan = DeliveryPlan(**record["plan"])
    run_id = record["run_id"]
    title = record["title"]
    evidence = record["evidence"]
    base = record["base"]
    revision = base.get("revision", 0) + 1
    entry = dict(run_id=run_id, revision=revision, pack_id=evidence["pack_id"],
                 evidence_release_sha256=evidence["release_sha256"])
    route = dict(**plan.to_dict(), **entry)
    with tempfile.TemporaryDirectory(prefix=".delivery-", dir=root / ".videotb") as path:
        stage = Path(path) / "candidate"
        folder = stage / "deliveries" / run_id
        folder.mkdir(parents=True)
        document, project = build_document(plan, catalog, record["segment_ids"], run_id=run_id,
            revision=revision, evidence_sha=entry["evidence_release_sha256"],
            llm=options.get("llm"), cancelled=options.get("cancelled"), max_tokens=record.get("max_tokens"),
            academic_draft=record.get("academic_draft"), repair=record.get("repair", True),
            image_root=root if record.get("media_mode", "ocr") != "off" else None)
        (folder / "document.json").write_bytes(canonical(document))
        (folder / "route_result.json").write_bytes(canonical(route))
        try:
            validation, figures = render_delivery(root, folder, title, plan, document, catalog, project,
                                                  cancelled=options.get("cancelled"))
        except DeliveryError as exc:
            exc.draft = document
            raise
        if "quiz.json" in plan.files:
            write_quiz(folder, document, catalog.validate_refs)
        planned = [name for name in (*plan.files, *plan.optional_files) if name != "bundle.zip"
                   and (folder / name).is_file()]
        if "bundle.zip" in plan.files:
            write_bundle(folder, document, catalog, figures, planned)
            planned.append("bundle.zip")
        files = [*CONTROL_FILES, *planned, *(item["path"] for item in figures)]
        if "generated_project/" in plan.files:
            files.extend(path.relative_to(folder).as_posix() for path in sorted(
                (folder / "generated_project").rglob("*")) if path.is_file())
        (folder / "validation_report.json").write_bytes(canonical(validation))
        artifacts, generated = [], []
        for name in dict.fromkeys(files):
            source = release_path(folder, name)
            kind = {"md": "markdown", "jpg": "figure"}.get(source.suffix[1:], source.suffix[1:])
            sha = file_digest(source)
            artifacts.append(dict(path=_logical(entry, name), sha256=sha, kind=kind))
            if name not in (*CONTROL_FILES, "bundle.zip", "quiz.json", "quiz.csv"):
                generated.append((name, sha))
        require(all(name in planned or (name == "generated_project/" and any(
                rel.startswith(name) for rel in files)) for name in plan.files), "缺少承诺的交付文件")
        manifest = dict(manifest_version=1, kind="delivery", **entry, audience_preset=plan.audience_preset,
                        preset_version=plan.preset_version, template_id=plan.template_id,
                        template_hash=plan.template_hash, primary=_logical(entry, plan.primary),
                        artifacts=[a for a in artifacts if a["path"] not in {
                            _logical(entry, name) for name in CONTROL_FILES}],
                        files=artifacts, figures=figures, validation=validation)
        content = {key: value for key, value in document.items() if key not in ("run_id", "revision")}
        manifest["content_key"] = digest(canonical([title, content, plan.to_dict(), validation, generated]))
        delivery = _commit(root, stage, entry, manifest, base, evidence, options.get("cancelled"))
    with write_lock(root):
        (root / _attempt_path(run_id)).unlink(missing_ok=True)
    return delivery


def _attempts(root, catalog, records, options):
    from . import Cancelled, PipelineError

    attempts, successes = [], []
    progress = options.get("report")
    aborted = False
    for i, record in enumerate(records):
        audience = record["audience_preset"]
        if progress:
            progress("report", 0.35 + 0.60 * i / len(records), f"生成 {audience} 交付")
        try:
            check_cancelled(options.get("cancelled"))
            delivery = _generate_one(root, record, catalog, options)
        except Cancelled:
            attempts.append(_failed(root, record, "canceled", "canceled", "任务已取消"))
            aborted = True
        except (PipelineError, DeliveryConflict, OSError, ValueError, KeyError, TypeError,
                AttributeError, subprocess.SubprocessError) as exc:
            code = "revision_conflict" if isinstance(exc, DeliveryConflict) else getattr(exc, "code", "delivery_failed")
            message = str(exc) if not isinstance(exc, (KeyError, TypeError, AttributeError)) else "交付数据格式无效"
            attempts.append(_failed(root, record, "failed", code, message, draft=getattr(exc, "draft", None)))
        else:
            attempts.append(dict(run_id=delivery["run_id"], audience_preset=audience, status="published",
                                 revision=delivery["revision"]))
            successes.append(delivery)
    first = successes[0] if successes else {}
    target = str(release_path(root, first["primary"].rstrip("/"))) if first else ""
    suffix = Path(target).suffix[1:]
    export_type = "project" if first.get("primary", "").endswith("/") else {"md": "markdown"}.get(suffix, suffix)
    usage = getattr(options.get("llm"), "usage", None)
    errors = [f"{item['audience_preset']}：{item['error']}" for item in attempts if item["status"] != "published"]
    return dict(engine="presets", delivery_attempts=attempts, deliveries=successes, canceled=aborted,
                audience_preset=[item["audience_preset"] for item in attempts],
                usage=usage.to_dict() if usage else {},
                target=target, template_id=first.get("template_id", ""), export_type=export_type,
                deliverables=[Path(a["path"]).name for a in first.get("artifacts", []) if a["kind"] != "figure"],
                validation=dict(passed=not errors, errors=errors, warnings=[
                    f"{item['audience_preset']}：{warning}" for item in successes
                    for warning in item["validation"]["warnings"]]))


def generate_deliveries(root, evidence, index, plan, options):
    from .delivery_document import Catalog

    with pin_releases(root, evidence, {}):
        pack = release_snapshot(root, evidence)[-1]
        catalog = Catalog(pack)
        order = list(dict.fromkeys(sid for entry in index.get("segments", [])
                                   for sid in entry.get("evidence_segment_ids", [])))
        order = order or list(catalog.segments)
        require(all(sid in catalog.segments for sid in order), "材料投影指向其他证据版本")
        base = ptrs(root)
        records = [
            dict(run_id=uuid4().hex, audience_preset=item.audience_preset, plan=item.to_dict(),
                 title=options.get("title") or index.get("title") or root.name, evidence=_stamp(evidence),
                 max_tokens=options.get("max_tokens"), repair=options.get("repair", True),
                 media_mode=options.get("media_mode", "ocr"),
                 base=base.get(item.audience_preset, {}).get("history", [{}])[0], segment_ids=order)
            for item in plan
        ]
        if options.get("academic_draft") is not None:
            for record in records:
                if record["audience_preset"] == "academic":
                    record["academic_draft"] = options["academic_draft"]
        return _attempts(root, catalog, records, options)


def retry_record(root, run_id):
    record = _pointer(root, _attempt_path(run_id))
    if not record or record["status"] != "failed":
        raise FileNotFoundError("找不到可重试的失败场景")
    plan = DeliveryPlan(**record["plan"])
    with write_lock(root):
        _check_base(root, _index_path(plan.audience_preset), record["evidence"], record["base"])
    available = resolve_presets([plan.audience_preset], template_id=plan.template_id,
                                export=plan.requested_export, pdf=plan.pdf_enabled)[0]
    if (available.preset_hash, available.template_hash) != (plan.preset_hash, plan.template_hash):
        raise DeliveryConflict("预设或模板内容已变化，请使用当前版本新建任务")
    check_export_capabilities((plan,))
    return record


def retry_delivery(ws, record, options):
    from .delivery_document import Catalog
    from .publication import collect_releases

    evidence = record["evidence"]
    with pin_releases(ws.root, evidence, {}):
        _check_base(ws.root, _index_path(record["audience_preset"]), evidence, record["base"])
        collect_releases(ws.root)
        catalog = Catalog(release_snapshot(ws.root, evidence)[-1])
        result = _attempts(ws.root, catalog, [record], options)
    with write_lock(ws.root):
        current, _ = publication_pointers(ws.root)
        if _stamp(current) == _stamp(evidence):
            data = ws.manifest()
            replacements = {item["run_id"]: item for item in result["delivery_attempts"]}
            prior = data.get("delivery_attempts", [])
            data["delivery_attempts"] = [replacements.pop(item["run_id"], item) for item in prior]
            data["delivery_attempts"].extend(replacements.values())
            attempts = data["delivery_attempts"]
            data.update(deliveries=published(ws.root), status="canceled" if result["canceled"] else
                        "error" if any(item["status"] == "failed" for item in attempts) else "done")
            data["error"] = "；".join(item.get("error", "") for item in attempts if item["status"] == "failed")
            atomic_copy(ws.root / "manifest.json", canonical(data))
    collect_releases(ws.root)
    info = ws.info()
    return {**info, "report": result, "delivery_attempts": result["delivery_attempts"]}


def find_entry(root, run_id, revision=None):
    if not RUN.fullmatch(run_id):
        raise FileNotFoundError("场景交付不存在")
    for entry in retained(root):
        if entry["run_id"] == run_id and (revision is None or str(entry["revision"]) == revision):
            return entry
    raise FileNotFoundError("场景交付不存在")


def portable_attempts(root, evidence, indices):
    """Carry retry records whose frozen evidence and base both survive the export."""
    from .publication import portable_paths

    for path in sorted(release_path(root, ATTEMPTS).glob("*.json")):
        try:
            record = read_json(path)
        except FileNotFoundError:
            continue
        if record["evidence"] != _stamp(evidence):
            continue
        head = indices.get(record["audience_preset"], {}).get("history", [{}])[0]
        if record["base"] == head:
            relative = _attempt_path(record["run_id"])
            record.pop("draft", None)
            yield relative, canonical(portable_paths(record, root))
