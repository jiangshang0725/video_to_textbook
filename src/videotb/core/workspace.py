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
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .frames import frame_seconds, hhmmss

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
    def srt_files(self) -> list[Path]:
        # 正常在 transcript/ 下；用户手动把 .srt 丢到工作区根目录也要认
        found = list(self.transcript_dir.glob("*.srt")) + list(self.root.glob("*.srt"))
        return sorted({p.resolve(): p for p in found if p.is_file()}.values())

    def txt_files(self) -> list[Path]:
        return sorted(self.transcript_dir.glob("*.txt"))

    def audio_files(self) -> list[Path]:
        return sorted(self.audio_dir.glob("*.wav"))

    def frame_files(self) -> list[Path]:
        items = [p for p in self.frames_dir.glob("*.jpg") if frame_seconds(p.name) >= 0]
        return sorted(items, key=lambda p: frame_seconds(p.name))

    def first_transcript(self) -> Path | None:
        """优先 srt（有时间轴），其次 txt。"""
        srts, txts = self.srt_files(), self.txt_files()
        return (srts or txts or [None])[0]

    def md_path(self, name: str | None = None) -> Path | None:
        if name:
            p = self.root / name
            return p if p.exists() else None
        for n in MD_FILES:
            p = self.root / n
            if p.exists():
                return p
        return None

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
                return json.loads(p.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {}
        return {}

    def info(self) -> dict:
        frames = self.frame_files()
        mds = self.markdown_files()
        audio = self.audio_files()
        transcript = self.first_transcript()
        manifest = self.manifest()

        display = manifest.get("title") or ""
        if not display:
            display = transcript.stem if transcript else self.root.name
            display = re.sub(r"^\d+-\d+\.", "", display) or self.root.name

        return {
            "name": self.root.name,
            "path": str(self.root),
            "display": display[:80],
            "frames": len(frames),
            "duration": manifest.get("duration", 0),
            "audio": [a.name for a in audio],
            "audio_size": sum(a.stat().st_size for a in audio if a.exists()),
            "transcript": transcript.name if transcript else "",
            "markdown": mds,
            "markdown_files": mds,
            "report": manifest.get("report", {}),
            "updated": max([p.stat().st_mtime for p in self.root.rglob("*") if p.is_file()], default=0),
            "updated_text": datetime.fromtimestamp(
                max([p.stat().st_mtime for p in self.root.rglob("*") if p.is_file()], default=0)
            ).strftime("%Y-%m-%d %H:%M") if any(self.root.rglob("*")) else "",
            "status": manifest.get("status", "done"),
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


def export_zip(workspace: Workspace, dest: Path | None = None) -> Path:
    """把工作区打包成 zip（不含音频，体积太大）。"""
    import zipfile

    dest = dest or workspace.root / f"{workspace.root.name}.zip"
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as zf:
        for p in workspace.root.rglob("*"):
            if not p.is_file() or p.name == dest.name:
                continue
            if "audio" in p.relative_to(workspace.root).parts:
                continue
            zf.write(p, p.relative_to(workspace.root).as_posix())
    return dest
