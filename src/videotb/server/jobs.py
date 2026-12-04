# -*- coding: utf-8 -*-
"""后台作业：单进程线程池 + 内存日志 + 取消信号。

为什么不用 asyncio/第三方队列：本项目是本地单用户工具，
一个 ``threading.Thread`` + 事件对象已经足够，且没有额外依赖。
"""

from __future__ import annotations

import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from typing import Any

from ..config import API_KEY_MASK, Settings
from ..core import Cancelled, PipelineError
from ..core.pipeline import STAGE_LABELS, run as run_pipeline

MAX_LOG_LINES = 4000


@dataclass
class LogLine:
    seq: int
    t: float
    level: str
    msg: str

    def to_dict(self) -> dict:
        return {"seq": self.seq, "t": round(self.t, 3), "level": self.level, "msg": self.msg}


@dataclass
class Job:
    id: str
    action: str
    params: dict
    status: str = "queued"          # queued | running | done | error | canceled
    stage: str = ""
    stage_label: str = ""
    progress: float = 0.0
    message: str = "排队中"
    created: float = field(default_factory=time.time)
    started: float | None = None
    ended: float | None = None
    result: dict | None = None
    error: str = ""
    logs: list[LogLine] = field(default_factory=list)
    done_stages: set[str] = field(default_factory=set)
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)
    thread: threading.Thread | None = field(default=None, repr=False)

    # ---------------------------------------------------- 日志
    def log(self, level: str, msg: str) -> None:
        self.logs.append(LogLine(len(self.logs) + 1, time.time(), level, msg))
        if len(self.logs) > MAX_LOG_LINES:
            del self.logs[: len(self.logs) - MAX_LOG_LINES]
        self.message = msg

    def report(self, stage: str, fraction: float, message: str) -> None:
        # 进入新阶段 = 上一阶段结束（这样即使某阶段快到没有中间 tick，步进器也不会漏标）
        if stage != self.stage and self.stage not in ("", "done", "prepare"):
            self.done_stages.add(self.stage)
        if stage not in ("done",):
            self.stage = stage
            self.stage_label = STAGE_LABELS.get(stage, stage)
        self.progress = max(self.progress, min(1.0, float(fraction)))
        if fraction >= 0.999 and stage not in ("done", "prepare"):
            self.done_stages.add(stage)
        self.log("progress", f"[{STAGE_LABELS.get(stage, stage)}] {message}")

    # ---------------------------------------------------- 快照
    def snapshot(self, since: int = 0) -> dict:
        elapsed = (self.ended or time.time()) - (self.started or self.created)
        return {
            "id": self.id,
            "action": self.action,
            "status": self.status,
            "stage": self.stage,
            "stage_label": self.stage_label,
            "progress": round(self.progress, 4),
            "message": self.message,
            "elapsed": round(elapsed, 1),
            "created": self.created,
            "result": self.result,
            "error": self.error,
            "done_stages": sorted(self.done_stages),
            "params": {k: v for k, v in self.params.items() if k not in ("ffmpeg",)},
            "log_count": len(self.logs),
            "logs": [line.to_dict() for line in self.logs if line.seq > since],
            "finished": self.status in ("done", "error", "canceled"),
        }


class JobManager:
    def __init__(self) -> None:
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()

    # ---------------------------------------------------- 查询
    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list(self, limit: int = 20) -> list[dict]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.created, reverse=True)[:limit]
        return [
            {
                "id": j.id,
                "action": j.action,
                "status": j.status,
                "progress": round(j.progress, 3),
                "message": j.message,
                "created": j.created,
            }
            for j in jobs
        ]

    def running(self) -> Job | None:
        with self._lock:
            for j in self._jobs.values():
                if j.status in ("queued", "running"):
                    return j
        return None

    # ---------------------------------------------------- 创建
    def start(self, settings: Settings, action: str = "full") -> Job:
        busy = self.running()
        if busy is not None:
            raise RuntimeError(f"已有任务在跑（{busy.id}），请等它结束或先取消")

        job = Job(id=uuid.uuid4().hex[:12], action=action, params=settings.to_dict())
        with self._lock:
            self._jobs[job.id] = job
        self._trim()
        thread = threading.Thread(target=self._work, args=(job, settings), name=f"job-{job.id}", daemon=True)
        job.thread = thread
        thread.start()
        return job

    def cancel(self, job_id: str) -> bool:
        job = self.get(job_id)
        if job is None or job.status in ("done", "error", "canceled"):
            return False
        job.cancel_event.set()
        job.log("warn", "收到取消请求，正在收尾…")
        return True

    # ---------------------------------------------------- 执行
    def _work(self, job: Job, settings: Settings) -> None:
        job.status = "running"
        job.started = time.time()
        job.log("info", f"开始任务 {job.id} · action={job.action}")
        job.log("info", f"输出目录：{settings.out_dir()}")
        try:
            result = run_pipeline(
                settings,
                action=job.action,
                report=job.report,
                cancelled=job.cancel_event.is_set,
            )
            job.result = result
            job.status = "done"
            job.progress = 1.0
            job.stage = "done"
            job.stage_label = "完成"
            steps = set(result.get("steps") or [])
            if "transcribe" in steps:
                steps.add("audio")
            job.done_stages |= steps
            job.log("success", f"完成：{result.get('frames', 0)} 张截图，用时 {result.get('elapsed', 0)}s")
        except Cancelled:
            job.status = "canceled"
            job.log("warn", "任务已取消")
        except PipelineError as exc:
            job.status = "error"
            job.error = str(exc)
            job.log("error", str(exc))
        except Exception as exc:  # noqa: BLE001 - 作业线程不能静默死掉
            job.status = "error"
            job.error = f"{type(exc).__name__}: {exc}"
            job.log("error", job.error)
            for line in traceback.format_exc().splitlines()[-8:]:
                job.log("error", line)
        finally:
            job.ended = time.time()
            if job.status == "done":
                job.progress = 1.0

    def _trim(self) -> None:
        with self._lock:
            if len(self._jobs) <= 30:
                return
            finished = sorted(
                (j for j in self._jobs.values() if j.status in ("done", "error", "canceled")),
                key=lambda j: j.ended or 0,
            )
            for job in finished[: len(self._jobs) - 30]:
                self._jobs.pop(job.id, None)


def public_settings(settings: Settings) -> dict[str, Any]:
    """给前端用的配置视图（附派生信息，密钥只给提示不给明文）。"""
    data = settings.to_dict()
    data["api_key"] = API_KEY_MASK if settings.api_key_effective() else ""
    ff = settings.ffmpeg_path()
    data["_ffmpeg_found"] = bool(ff)
    data["_ffmpeg_path"] = str(ff) if ff else ""
    data["_out_dir"] = str(settings.out_dir())
    data["_workspace_root"] = str(settings.workspace_root_path())
    data["_api_key_hint"] = settings.api_key_hint()
    data["_api_base"] = settings.api_base_effective()
    data["_api_model"] = settings.api_model_effective()
    data["_api_provider"] = settings.api_provider
    # 权重这类「本机有什么」的信息提前告诉界面，别等跑到一半才报 Errno 13
    try:
        from ..core.transcribe import find_local_models  # noqa: PLC0415

        data["_whisper_models"] = sorted(find_local_models())
    except Exception:  # noqa: BLE001
        data["_whisper_models"] = []
    data["_whisper_model_dir"] = str(settings.whisper_model_dir_path())
    return data


def merge_settings(current: Settings, incoming: dict) -> Settings:
    """合并前端提交的配置；密钥回传的是掩码时保留原值。"""
    incoming = dict(incoming or {})
    key = incoming.get("api_key")
    if key is None or key in (API_KEY_MASK, "***", ""):
        incoming.pop("api_key", None)
    return Settings.from_dict({**current.to_dict(), **incoming})
