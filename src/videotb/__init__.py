# -*- coding: utf-8 -*-
"""videotb —— 视频转图文教材工具链。

分层：
    videotb.config      配置与路径解析（含 API 预设、密钥来源）
    videotb.core.*      纯功能模块（媒体、转写、抽帧、粗稿、大模型、报告、Markdown、流水线）
    videotb.server.*    本地 Web UI（标准库 HTTP 服务 + SSE 日志流）
    videotb.cli         命令行入口
"""

from __future__ import annotations

__version__ = "0.7.0rc1"
__all__ = ["__version__"]
