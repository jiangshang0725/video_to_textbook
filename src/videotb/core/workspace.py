# -*- coding: utf-8 -*-
"""工作区：一次任务产出的目录，以及围绕它的发现 / 列举 / 安全取文件。

目录约定（与历史产物保持兼容）::

    <workspace>/
        audio/        *.wav
        transcript/   *.txt *.srt *.vtt *.json *.tsv
        frames/       frame_0001_000014s.jpg ...
        materials.md  教材初稿
        rough.md      按时间窗对齐的粗稿
        rough_slides.md 按幻灯片对齐的粗稿
        tutorial.md   大模型改写的终稿（可选）
        manifest.json 本次运行的参数与统计
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from .frames import frame_order, frame_seconds, hhmmss

if TYPE_CHECKING:
    from .publication import Publication

# 预览默认顺序：新结构优先，其次旧文件
MD_FILES = (
    "target_output/lesson.md",
    "ai_input_package/materials.md",
    "report.md",
    "tutorial.md",
    "materials.md",
    "rough_slides.md",
    "rough.md",
)
MD_SEARCH_DIRS = ("target_output", "ai_input_package", "")
SKIP_DIRS = {".pixi", ".git", ".idea", ".videotb", "src", "legacy", "node_modules",
             "__pycache__", ".venv", "venv", "dist", "build", "downloads", ".dsh"}


@dataclass
class Workspace:
    root: Path
    publication: Publication | None = field(default=None, repr=False, compare=False)

    @property
    def name(self) -> str:
        return self.publication.root.name if self.publication else self.root.name

    def recover_publication(self) -> bool:
        if self.publication is None:
            from .publication import recover

            return recover(self.root)
        return True

    def migrate_publication(self) -> dict:
        from .publication import migrate_legacy_release

        return migrate_legacy_release(self)

    def evidence_pack(self, pack_id: str | None = None) -> dict | None:
        from .evidence import read_pack

        return read_pack(self.root, pack_id)

    # -------------------------------------------------- 目录
    @property
    def audio_dir(self) -> Path:
        return self.root / "audio"

    @property
    def transcript_dir(self) -> Path:
        return self.root / "transcript"

    @property
    def frames_dir(self) -> Path:
        return self.root / "frames"

    def ensure(self) -> "Workspace":
        for d in (self.root, self.audio_dir, self.transcript_dir, self.frames_dir):
            d.mkdir(parents=True, exist_ok=True)
        return self

    # -------------------------------------------------- 列举
    def subtitle_files(self) -> list[Path]:
        """带时间轴的字幕文件：SRT / VTT / Whisper JSON。"""
        found = []
        for pattern in ("*.srt", "*.vtt"):
            found += list(self.transcript_dir.glob(pattern)) + list(self.root.glob(pattern))
        for path in self.transcript_dir.glob("*.json"):
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(data, dict) and isinstance(data.get("segments"), list):
                    found.append(path)
            except (OSError, json.JSONDecodeError):
                continue
        priority = {".srt": 0, ".vtt": 1, ".json": 2}
        return sorted(
            {p.resolve(): p for p in found if p.is_file()}.values(),
            key=lambda p: (priority.get(p.suffix.lower(), 9), p.name.lower()),
        )

    def srt_files(self) -> list[Path]:
        # 兼容旧调用：现在也接受 VTT / Whisper JSON。
        return self.subtitle_files()

    def txt_files(self) -> list[Path]:
        return sorted(self.transcript_dir.glob("*.txt"))

    def audio_files(self) -> list[Path]:
        return sorted(self.audio_dir.glob("*.wav"))

    def frame_files(self) -> list[Path]:
        items = [p for p in self.frames_dir.glob("*.jpg") if frame_seconds(p.name) >= 0]
        return sorted(items, key=frame_order)

    def first_transcript(self) -> Path | None:
        """优先 srt（有时间轴），其次 txt。"""
        srts, txts = self.srt_files(), self.txt_files()
        return (srts or txts or [None])[0]

    def md_path(self, name: str | None = None) -> Path | None:
        entry = self.markdown_entry(name)
        return entry[1] if entry else None

    def markdown_entry(self, name=None, *, release=None, asset_url=None):
        from .publication import READ_ERRORS, open_report, published_file, report_markdown

        if name and (Path(name).is_absolute() or Path(name).suffix.lower() not in (".md", ".markdown")):
            return None
        try:
            with open_report(self.root, release) as snapshot:
                if snapshot:
                    _, manifest, files, _, _, pack = snapshot
                    choices = ([name] if name else [manifest.get("primary"), "target_output/lesson.md", "report.md"])
                    for logical in choices:
                        if logical and Path(logical).suffix in (".md", ".markdown") and logical in files:
                            path = files[logical][0]
                            text = (report_markdown(path.read_text(encoding="utf-8"), logical, pack, asset_url)
                                    if asset_url else None)
                            return logical, path, text
                if release:
                    return None
        except READ_ERRORS:
            if release:
                return None
        if name:
            try:
                path = published_file(self.root, name)
            except READ_ERRORS:
                return None
            return (name, path, None) if path else None
        # manifest 记录的上次成功产物优先，避免切换 engine 后旧 target 抢占预览。
        report = self.manifest().get("report") or {}
        for key in ("target", "markdown"):
            value = report.get(key)
            if value:
                p = Path(str(value))
                if not p.is_absolute():
                    p = self.root / p
                try:
                    logical = p.relative_to(self.root).as_posix()
                    path = published_file(self.root, logical)
                except READ_ERRORS:
                    continue
                if path and path.suffix.lower() in (".md", ".markdown"):
                    return logical, path, None
        for n in MD_FILES:
            try:
                if path := published_file(self.root, n):
                    return n, path, None
            except READ_ERRORS:
                continue
        return None

    def materialize_report(self, release: str, dest: Path) -> Path:
        """Copy one historical report and its figures to a new portable directory."""
        from .evidence import asset_path, atomic_copy, require
        from .publication import _assets, open_report, release_path, report_markdown

        dest = Path(dest)
        with open_report(self.root, release) as snapshot:
            require(snapshot is not None, f"missing report release {release}")
            _, manifest, files, _, _, pack = snapshot
            dest.mkdir(parents=True, exist_ok=False)
            for rel, sha in dict(_assets(pack)).items():
                atomic_copy(release_path(dest, rel), asset_path(self.root, rel, sha))
            for rel, (path, _) in files.items():
                source = path
                if path.suffix in (".md", ".markdown"):
                    source = report_markdown(path.read_text(encoding="utf-8"), rel, pack).encode("utf-8")
                atomic_copy(release_path(dest, rel), source)
            return release_path(dest, manifest.get("primary") or next(
                rel for rel in files if rel.endswith(".md")))

    def markdown_files(self) -> list[str]:
        """工作区里所有 Markdown，按预览优先级排序（相对路径，可能带子目录）。"""
        found: list[str] = []
        for name in MD_FILES:
            if (self.root / name).exists():
                found.append(name)
        for sub in MD_SEARCH_DIRS:
            base = self.root / sub if sub else self.root
            try:
                for p in sorted(base.glob("*.md")):
                    rel = p.relative_to(self.root).as_posix()
                    if rel not in found:
                        found.append(rel)
            except OSError:
                continue
        return found

    # -------------------------------------------------- 元信息
    def manifest(self) -> dict:
        p = self.root / "manifest.json"
        if p.exists():
            try:
                return redact_manifest(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, json.JSONDecodeError, TypeError):
                return {}
        return {}

    def has_legacy_report(self, manifest: dict) -> bool:
        return bool(manifest.get("report") or any((self.root / name).is_file() for name in (
            "report.md", "report.json", "target_output/lesson.md", "target_output/lesson.tex",
            "target_output/lesson.ipynb", "target_output/lesson.pdf",
        )))

    def info(self) -> dict:
        from .delivery_publication import published as published_deliveries
        from .publication import OPTIONAL_REPORT, publication_status

        frames = self.frame_files()
        mds = self.markdown_files()
        audio = self.audio_files()
        transcript = self.first_transcript()
        manifest = self.manifest()
        published = publication_status(self.root, legacy_report=self.has_legacy_report(manifest))
        report = manifest.get("report")
        if not isinstance(report, dict):
            report = {}
        if report.get("raw") and not (self.root / OPTIONAL_REPORT).is_file():
            report = {**report, "raw": ""}

        display = manifest.get("title") or ""
        if not display:
            display = transcript.stem if transcript else self.name
            display = re.sub(r"^\d+-\d+\.", "", display) or self.name

        try:
            mtimes = [p.stat().st_mtime for p in self.root.rglob("*") if p.is_file()]
        except OSError:
            mtimes = []
        updated = max(mtimes, default=0)
        return {
            "name": self.name,
            "path": str(self.root),
            "display": display[:80],
            "frames": len(frames),
            "duration": manifest.get("duration", 0),
            "audio": [a.name for a in audio],
            "audio_size": sum(a.stat().st_size for a in audio if a.exists()),
            "transcript": transcript.name if transcript else "",
            "markdown": mds,
            "markdown_files": mds,
            "report": report,
            "audience_preset": manifest.get("audience_preset", []),
            "deliveries": published_deliveries(self.root),
            "delivery_attempts": manifest.get("delivery_attempts", []),
            "updated": updated,
            "updated_text": datetime.fromtimestamp(updated).strftime("%Y-%m-%d %H:%M") if updated else "",
            "status": manifest.get("status", "unknown"),
            **published,
        }

    def frame_items(self) -> list[dict]:
        return [
            {
                "name": p.name,
                "time": frame_seconds(p.name),
                "label": hhmmss(frame_seconds(p.name)),
                "size": p.stat().st_size,
                "url": f"/api/ws/{self.root.name}/file/frames/{p.name}",
            }
            for p in self.frame_files()
        ]

    def artifacts(self) -> list[dict]:
        out: list[dict] = []
        for p in sorted(self.root.iterdir(), key=lambda x: (x.is_dir(), x.name.lower())):
            if p.is_dir():
                if p.name in ("frames", "audio", "transcript", "ai_input_package", "target_output"):
                    n = len(list(p.rglob("*.*")))
                    out.append({"kind": "dir", "name": p.name, "size": 0, "count": n,
                                "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M"),
                                "open": f"/api/ws/{self.root.name}/list/{p.name}"})
                continue
            rel = p.name
            stamp = datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
            out.append({
                "kind": "file",
                "name": p.name,
                "size": p.stat().st_size,
                "mtime": stamp,
                "mtime_ts": p.stat().st_mtime,
                "ext": p.suffix.lower(),
                "md": p.suffix.lower() == ".md",
                "url": f"/api/ws/{self.root.name}/file/{rel}",
                "download": f"/api/ws/{self.root.name}/download/{rel}",
            })
        return out

    def tree_artifacts(self) -> list[dict]:
        """把 ai_input_package / target_output 里的文件也列出来（带相对路径）。"""
        out: list[dict] = []
        for sub in ("ai_input_package", "target_output"):
            base = self.root / sub
            if not base.is_dir():
                continue
            for p in sorted(base.iterdir(), key=lambda x: x.name.lower()):
                if not p.is_file():
                    continue
                rel = p.relative_to(self.root).as_posix()
                out.append({
                    "kind": "file",
                    "name": rel,
                    "size": p.stat().st_size,
                    "mtime": datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M"),
                    "mtime_ts": p.stat().st_mtime,
                    "ext": p.suffix.lower(),
                    "md": p.suffix.lower() in (".md", ".ipynb"),
                    "url": f"/api/ws/{self.root.name}/file/{rel}",
                    "download": f"/api/ws/{self.root.name}/download/{rel}",
                })
        return out


# ------------------------------------------------------------------ 工具

def redact_manifest(data: dict) -> dict:
    """返回不含明文密钥的 manifest 副本。"""
    if not isinstance(data, dict):
        return {}
    out = json.loads(json.dumps(data, ensure_ascii=False))
    settings = out.get("settings")
    if isinstance(settings, dict) and settings.get("api_key"):
        settings["api_key"] = "***"
    params = out.get("params")
    if isinstance(params, dict) and params.get("api_key"):
        params["api_key"] = "***"
    return out


def safe_join(root: Path, rel: str) -> Path:
    """把相对路径拼到 root 上，并确保没有跑出去。"""
    root = Path(root).resolve()
    candidate = (root / rel.replace("\\", "/")).resolve()
    if candidate != root and root not in candidate.parents:
        raise PermissionError(f"路径越界：{rel}")
    return candidate


def discover(workspace_root: Path, limit: int = 60) -> list[Workspace]:
    """扫描输出根目录，识别像工作区的文件夹。"""
    root = Path(workspace_root)
    found: list[Workspace] = []
    if not root.is_dir():
        return found
    for child in root.iterdir():
        # `_` 开头是测试/临时产物（_smoke_output、_lec_check_*、_tr_check_*），
        # 它们同样有 frames/ 与 target_output/，混进列表会让「刚跑完」选错工作区。
        if (not child.is_dir() or child.name in SKIP_DIRS
                or child.name.startswith(".") or child.name.startswith("_")):
            continue
        try:
            if (child / "materials.md").exists() or (child / "transcript").is_dir() or (child / "frames").is_dir():
                found.append(Workspace(child))
        except OSError:
            continue
    found.sort(key=lambda w: w.info().get("updated", 0), reverse=True)
    return found[:limit]


def dir_size(path: Path) -> int:
    total = 0
    for p in Path(path).rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def human_size(num: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if num < 1024 or unit == "TB":
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TB"


def remove_workspace(path: Path) -> None:
    """删除工作区（调用方负责二次确认）。"""
    shutil.rmtree(Path(path), ignore_errors=False)


def export_zip(workspace: Workspace, dest: Path | None = None, *, migrate_v1=False) -> Path:
    """Write and verify a portable snapshot before replacing the target archive."""
    from .delivery_publication import ptrs
    from .publication import pin_releases, publication_pointers, zip_snapshot

    dest = dest or workspace.root / f"{workspace.root.name}.zip"
    pointers = publication_pointers(workspace.root)
    indices = ptrs(workspace.root)
    deliveries = [entry for pointer in indices.values() for entry in pointer["history"][:1]]
    with pin_releases(workspace.root, *pointers, deliveries=deliveries):
        members = zip_snapshot(workspace, pointers=pointers, migrate_v1=migrate_v1, deliveries=indices)
        _write_zip(dest, members)
    return dest


def _write_zip(dest, members):
    import hashlib
    import os
    import tempfile
    import zipfile

    from .evidence import replace_file, require

    with tempfile.NamedTemporaryFile(prefix=".export-", suffix=".zip", dir=dest.parent, delete=False) as temp:
        path = Path(temp.name)
    try:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for relative, (source, _) in sorted(members.items()):
                if isinstance(source, Path):
                    archive.write(source, relative)
                else:
                    archive.writestr(relative, source)
        with zipfile.ZipFile(path) as archive:
            require(sorted(archive.namelist()) == sorted(members), "ZIP members do not match release snapshot")
            for relative, (_, sha) in members.items():
                digest = hashlib.sha256()
                with archive.open(relative) as stream:
                    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                        digest.update(chunk)
                require(digest.hexdigest() == sha, f"ZIP digest mismatch {relative}")
        with path.open("r+b") as stream:
            os.fsync(stream.fileno())
        replace_file(path, dest)
    finally:
        path.unlink(missing_ok=True)
