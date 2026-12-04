# -*- coding: utf-8 -*-
"""核心功能模块。

约定：所有耗时函数都接收可选 ``report`` 回调，
签名 ``report(stage: str, fraction: float, message: str) -> None``，
fraction 取值 0~1，由调用方（CLI 或 Web 作业）转换成进度条。
"""

from __future__ import annotations

from typing import Callable

ReportFn = Callable[[str, float, str], None]


class PipelineError(RuntimeError):
    """流水线可预期的失败（缺 ffmpeg、视频打不开等）。"""


class Cancelled(RuntimeError):
    """用户取消。"""


def noop_report(stage: str, fraction: float, message: str) -> None:  # pragma: no cover
    pass


__all__ = ["ReportFn", "PipelineError", "Cancelled", "noop_report"]
