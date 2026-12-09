# -*- coding: utf-8 -*-
"""抽帧：固定间隔 + 场景变化双路触发（沿用旧算法，改为可上报进度、可取消）。

保留旧版文件名约定 ``frame_0001_000014s.jpg``：
``rough`` 模块与历史输出目录都靠这个命名反解时间戳，不能改。
"""

from __future__ import annotations

import math
import re
import shutil
from dataclasses import asdict, dataclass
from pathlib import Path

from . import Cancelled, PipelineError, ReportFn

_FRAME_SEC_RE = re.compile(r"_(\d{6})s\.jpg$")


@dataclass
class FrameInfo:
    index: int
    time_sec: float
    path: Path
    reason: str
    time_source: str = "recorded"
    precision_ms: int = 1

    def to_dict(self, root: Path) -> dict:
        return {
            "index": self.index,
            "time": round(self.time_sec, 1),
            "name": self.path.name,
            "rel": self.path.relative_to(root).as_posix() if root in self.path.parents else str(self.path),
            "reason": self.reason,
        }


def frame_seconds(name: str) -> int:
    match = _FRAME_SEC_RE.search(name)
    return int(match.group(1)) if match else -1


def frame_order(path: Path) -> tuple[int, int, str]:
    counter = re.match(r"frame_(\d+)_", path.name)
    return frame_seconds(path.name), int(counter[1]) if counter else 0, path.name


def hhmmss(sec: float) -> str:
    total = int(sec)
    return f"{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def extract_frames(
    video_path: Path,
    frames_dir: Path,
    *,
    fixed_interval_sec: int = 20,
    scene_threshold: float = 0.18,
    min_gap_sec: int = 5,
    scene_check_step: int = 5,
    save_width: int = 1280,
    jpeg_quality: int = 80,
    enable_scene_detect: bool = True,
    limit_seconds: float = 0.0,
    report: ReportFn | None = None,
    cancelled=None,
    scan: dict | None = None,
) -> list[FrameInfo]:
    """返回抽到的帧列表。参数含义见 config.Settings 同名项。"""
    if fixed_interval_sec <= 0:
        raise PipelineError("fixed_interval 必须大于 0")
    if min_gap_sec < 0:
        raise PipelineError("min_gap 不能小于 0")
    if scene_check_step <= 0:
        raise PipelineError("scene_check_step 必须大于 0")
    if not (1 <= jpeg_quality <= 100):
        raise PipelineError("jpeg_quality 必须在 1~100 之间")

    try:
        import cv2  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover
        raise PipelineError("缺少 opencv-python，无法抽帧") from exc

    frames_dir.mkdir(parents=True, exist_ok=True)
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise PipelineError(f"打不开视频：{video_path}")

    fps = cap.get(cv2.CAP_PROP_FPS) or 0.0
    total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if fps <= 0:
        cap.release()
        raise PipelineError("读不到视频 FPS")
    if total_frames <= 0:
        cap.release()
        raise PipelineError("读不到视频帧数（文件可能损坏或不支持）")

    effective_total = total_frames
    if limit_seconds and limit_seconds > 0:
        effective_total = min(total_frames, int(limit_seconds * fps))

    fixed_interval_frames = max(1, int(fixed_interval_sec * fps))
    min_gap_frames = max(1, int(min_gap_sec * fps))

    saved: list[FrameInfo] = []
    last_saved_frame = -(10 ** 9)
    prev_gray = None
    frame_id = 0
    save_id = 1
    report_step = max(1, effective_total // 200)

    if report:
        report(
            "frames",
            0.0,
            f"FPS={fps:.1f} 总帧={total_frames} 时长≈{total_frames / fps:.0f}s "
            f"间隔={fixed_interval_sec}s 场景检测={'on' if enable_scene_detect else 'off'}",
        )

    while frame_id < effective_total:
        if cancelled is not None and cancelled():
            cap.release()
            raise Cancelled("抽帧被取消")

        if not cap.grab():
            break

        is_fixed = frame_id % fixed_interval_frames == 0
        need_scene = enable_scene_detect and frame_id % scene_check_step == 0

        if not is_fixed and not need_scene:
            frame_id += 1
            continue

        ok, frame = cap.retrieve()
        if not ok:
            break

        reason = "fixed" if is_fixed else None
        if need_scene:
            # 先按 1/16 像素抽样再算灰度，1080p 场景检测从 ~25ms 降到 ~4ms
            sampled = frame[::4, ::4]
            gray_small = cv2.resize(cv2.cvtColor(sampled, cv2.COLOR_BGR2GRAY), (160, 90))
            if prev_gray is not None:
                score = cv2.absdiff(gray_small, prev_gray).mean() / 255.0
                if score > scene_threshold:
                    reason = f"scene_{score:.3f}"
            prev_gray = gray_small

        if reason is not None and frame_id - last_saved_frame >= min_gap_frames:
            time_sec = frame_id / fps
            frame_path = frames_dir / f"frame_{save_id:04d}_{int(time_sec):06d}s.jpg"
            out = frame
            h, w = out.shape[:2]
            if save_width and save_width > 0 and w > save_width:
                out = cv2.resize(out, (save_width, int(h * save_width / w)))
            # 不能用 cv2.imwrite：Windows 上路径含中文它会静默失败（用户的目录名就是中文），
            # 结果一张都没存下来，报告自然退化成「只有音频」。
            ok, buf = cv2.imencode(".jpg", out, [cv2.IMWRITE_JPEG_QUALITY, jpeg_quality])
            if not ok:
                raise PipelineError(f"截图编码失败：{frame_path.name}")
            frame_path.write_bytes(buf.tobytes())
            saved.append(FrameInfo(save_id, time_sec, frame_path, reason, "frame_rate",
                                   max(1, math.ceil(1000 / fps))))
            last_saved_frame = frame_id
            save_id += 1

        frame_id += 1
        if report and frame_id % report_step == 0:
            frac = min(0.995, frame_id / max(1, effective_total))
            report("frames", frac, f"{hhmmss(frame_id / fps)} / {hhmmss(effective_total / fps)} · 已存 {len(saved)} 张")

    cap.release()
    if scan is not None:
        from .evidence import milliseconds

        scan["end_ms"] = milliseconds(frame_id / fps)
    # 只有本轮成功完成才清理旧帧/旧 OCR 缓存；失败时保留上一版。
    saved_names = {item.path.name for item in saved}
    for old in frames_dir.glob("frame_*_*s.jpg"):
        if old.name not in saved_names:
            try:
                old.unlink()
            except OSError:
                pass
    shutil.rmtree(frames_dir / "_ocr", ignore_errors=True)
    if report:
        report("frames", 1.0, f"抽帧完成，共 {len(saved)} 张")
    return saved


def frames_as_dict(frames: list[FrameInfo]) -> list[dict]:
    return [{k: (str(v) if isinstance(v, Path) else v) for k, v in asdict(f).items()
             if k not in ("time_source", "precision_ms")} for f in frames]
