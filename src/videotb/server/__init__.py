# -*- coding: utf-8 -*-
"""本地 Web UI 服务端。"""

from __future__ import annotations

from .app import build_server, serve

__all__ = ["serve", "build_server"]
