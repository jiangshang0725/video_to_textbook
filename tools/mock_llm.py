#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""一个假的 OpenAI 兼容服务，用来离线测试报告链路。

    python tools/mock_llm.py --port 8899

它实现 ``GET /v1/models`` 与 ``POST /v1/chat/completions``：
- 收到「路由」类提示词 → 返回 route_result JSON
- 收到「生成」类提示词 → 从提示词的推荐结构里抄出二级标题，编一篇结构完整的讲义

内容质量不重要，重要的是**形状固定、可断言**，这样冒烟测试不依赖任何网络和模型。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CALLS = {"chat": 0, "models": 0, "route": 0, "generate": 0}
LOCK = threading.Lock()

FILLER = (
    "这一节把素材里的讲解整理成书面语，保留原来的推理顺序，去掉口头禅与重复表达。"
    "涉及参数与结论时以画面文字为准，素材没有展开的部分明确标注，不做补充推断。"
)


def _flatten(messages: list[dict]) -> str:
    parts: list[str] = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    parts.append(str(part.get("text") or ""))
    return "\n".join(parts)


def _is_route(prompt: str) -> bool:
    """路由提示词与生成提示词都含 video_type 字段，所以按各自的独有标记判断。"""
    if "【视频结构化材料】" in prompt or "推荐结构" in prompt:
        return False
    return "素材摘要：" in prompt or "内容分类器" in prompt or '"confidence"' in prompt


def _route_reply(prompt: str) -> dict:
    export = "markdown"
    match = re.search(r"recommended_export_type\"\s*:\s*\"([a-z]+)", prompt)
    if match:
        export = match.group(1)
    is_math = ("公式" in prompt or "推导" in prompt or "定理" in prompt)
    is_code = ("代码" in prompt or "python" in prompt.lower())
    if is_code:
        video_type, template = "code", "code_ipynb"
        export = "ipynb" if export == "markdown" else export
    elif is_math:
        video_type, template = "math_derivation", "lecture_document"
    else:
        video_type, template = "other", "lecture_document"
    return {
        "video_type": video_type,
        "main_topic": "mock 主题",
        "sub_topic": "mock 子主题",
        "recommended_export_type": export,
        "template_id": template,
        "need_images": True,
        "need_code_cells": video_type == "code",
        "need_project_structure": False,
        "confidence": 0.9,
        "reason": "mock 路由：按关键词判断",
    }


def _headings(prompt: str) -> list[str]:
    """从提示词的推荐结构里抽出二级标题，模仿真实模型照结构写。"""
    found: list[str] = []
    for line in prompt.splitlines():
        text = line.strip()
        if text.startswith("## "):
            name = text[3:].strip()
            if name and name not in found and not name.startswith("<"):
                found.append(name)
    return found


def _page_numbers(prompt: str) -> list[int]:
    pages: list[int] = []
    for match in re.finditer(r"页(\d+)", prompt):
        page = int(match.group(1))
        if page not in pages:
            pages.append(page)
    return sorted(pages)


def _plan_reply(prompt: str) -> str:
    """讲解文档的「章节计划」：把页号四页一组切块，返回合法 JSON。"""
    pages = _page_numbers(prompt) or [1]
    chapters = []
    for i in range(0, len(pages), 4):
        group = pages[i:i + 4]
        chapters.append({"title": f"mock 模块 {len(chapters) + 1}", "pages": group})
    return json.dumps({"chapters": chapters}, ensure_ascii=False)


def _chapter_reply(prompt: str) -> str:
    """讲解文档的章节正文：给 2 段形态正确的正文（含 LaTeX 与一个小标题）。"""
    return (
        "### mock 小节\n\n"
        "这一章把素材里的若干板书页合并成一段连贯讲解，用来验证装配链路。"
        "素材里的结论写成 $x(t)=\\sum_n c_n e^{jn\\omega_0 t}$，"
        "并说明这一步为什么可以这样变形。\n\n"
        "第二段继续说明推导的中间步骤，公式独立成行：\n\n"
        "$$\n\\int_{T} e^{jn\\omega_0 t}\\,e^{-jm\\omega_0 t}\\,dt=\n"
        "\\begin{cases}0,&n\\neq m\\\\ T,&n=m\\end{cases}\n$$\n\n"
        "最后给出结论与适用条件，素材没有展开的部分保持空白。\n"
    )


def _map_reply(prompt: str) -> str:
    return ("- 本讲要解决的核心问题：把复杂信号拆成一组正交基上的投影系数。\n"
            "- 主线：基 → 正交 → 正交信号级 → 系数 → 谱 → 连续化。\n"
            "- 贯穿全讲的一条规则：时域周期对应频域离散。\n")


def _lecture_section_reply(prompt: str) -> str:
    """速查表 / 术语勘误 / 自测题都用「【讲解正文】」做输入，按小节名分别回。"""
    if "术语" in prompt:
        return ("| 原始写法 | 正确术语 | 判断依据 |\n|---|---|---|\n"
                "| mock 错词 | mock 正确词 | 页1 00:00:00 画面 |\n")
    if "自测题" in prompt:
        return ("1. mock 问题一？\n   **答案要点**：mock 答案一。\n"
                "2. mock 问题二？\n   **答案要点**：mock 答案二。\n")
    return ("| 主题 | 结论 | 用途 |\n|---|---|---|\n"
            "| mock 主题 | $E=mc^2$ | 验证速查表渲染 |\n")


def _tex_reply() -> str:
    return r"""\documentclass[UTF8]{ctexart}
\usepackage{amsmath}
\usepackage{amssymb}
\usepackage{mathtools}
\usepackage{amsthm}
\usepackage{geometry}
\geometry{a4paper, margin=2.5cm}
\title{mock 讲义}
\author{AI 教学视频整理}
\date{\today}
\begin{document}
\maketitle
\section{学习目标}
\begin{enumerate}
  \item 理解 mock 生成的讲义结构。
\end{enumerate}
\section{核心概念}
由 mock\_llm 生成，用于验证 LaTeX 导出与编译链路。
\begin{equation}
  E = mc^2
\end{equation}
\section{总结}
结构对、内容无实际意义。
\end{document}
"""


def _project_reply() -> str:
    """工程类模板要的 <file path="..."> 文件块。"""
    return """<file path="README.md">
# mock 生成的项目

## 项目说明
由 mock_llm 生成的占位工程，用于验证工程树导出与校验链路。

## 安装
```bash
pip install -r requirements.txt
```

## 运行
```bash
python src/main.py
```

## 环境变量
复制 `.env.example` 为 `.env`，填入 `API_KEY`。

## 注意事项
- 这是测试产物，不包含真实逻辑。
</file>

<file path="requirements.txt">
langchain
python-dotenv
</file>

<file path=".env.example">
API_KEY=your_key_here
</file>

<file path="src/main.py">
from dotenv import load_dotenv


def main() -> None:
    load_dotenv()
    # TODO: 按视频内容实现具体逻辑
    print("mock project")


if __name__ == "__main__":
    main()
</file>
"""


def _generate_reply(prompt: str) -> str:
    if "<file path=" in prompt and "README.md" in prompt:
        return _project_reply()
    if "\\documentclass" in prompt and "ctexart" in prompt:
        return _tex_reply()

    if "【分页清单】" in prompt:
        return _plan_reply(prompt)
    if "【每页素材】" in prompt:
        return _chapter_reply(prompt)
    if "【章节计划】" in prompt:
        return _map_reply(prompt)
    if "【讲解正文】" in prompt:
        return _lecture_section_reply(prompt)
    # 只从「素材正文」里取截图名：模板里的写法示例不能当素材用
    materials = prompt.split("【视频结构化材料】", 1)[-1]
    frames = re.findall(r"frames/frame_\d{4}_\d{6}s\.jpg", materials)
    wants_notebook = ("<!-- cell -->" in prompt or "Jupyter" in prompt or "notebook" in prompt.lower())
    headings = _headings(prompt) or ["一、学习目标", "二、核心概念", "三、本节总结"]
    lines = ["# mock 生成的讲义", ""]
    lines += ["> 由 mock_llm 生成，用于验证报告链路与结构校验（内容无实际意义）。", ""]
    for i, heading in enumerate(headings):
        if wants_notebook:
            lines += ["<!-- cell -->", f"## {heading}", "", FILLER, ""]
            lines += ["```python", "import json", "print('mock cell')", "```", ""]
        else:
            lines += [f"## {heading}", "", f"{FILLER}", ""]
        if any(k in heading for k in ("分段", "推导", "步骤", "例题")):
            lines += [
                "### 00:00:00 - 00:03:00", "",
                f"这一段素材讲的是第 {i + 1} 部分内容，按时间顺序整理如下。", "",
            ]
            if frames:
                frame = frames[min(i, len(frames) - 1)]
                lines += [f"![图{i + 1}：对应画面]({frame})", "",
                          "> 图上标出了这一段的关键结论。", ""]
        elif any(k in heading for k in ("汇总", "知识点", "符号")):
            lines += ["1. 关键概念 A：素材里反复出现。", "2. 关键概念 B：与 A 配合使用。", ""]
        elif any(k in heading for k in ("复习", "练习", "总结")):
            lines += ["1. 复述本节的核心结论。", "2. 用自己的话解释关键公式。", ""]
        else:
            lines += ["- 要点一：基于素材整理。", "- 要点二：保留原讲解顺序。", ""]
    if wants_notebook:
        lines += ["<!-- cell -->", "## 常见报错", "", FILLER, ""]
    return "\n".join(lines).rstrip() + "\n"


class Handler(BaseHTTPRequestHandler):
    server_version = "mockllm/1.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass

    def _json(self, payload: dict, status: int = 200) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            with LOCK:
                CALLS["models"] += 1
            self._json({"object": "list", "data": [{"id": "mock-model", "object": "model"}]})
            return
        if self.path.rstrip("/").endswith("/stats"):
            with LOCK:
                self._json(dict(CALLS))
            return
        self._json({"error": "not found"}, 404)

    def do_POST(self) -> None:  # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError:
            self._json({"error": "bad json"}, 400)
            return

        prompt = _flatten(payload.get("messages") or [])
        with LOCK:
            CALLS["chat"] += 1
            if _is_route(prompt):
                CALLS["route"] += 1
                content = json.dumps(_route_reply(prompt), ensure_ascii=False)
            else:
                CALLS["generate"] += 1
                content = _generate_reply(prompt)

        self._json({
            "id": "chatcmpl-mock",
            "object": "chat.completion",
            "created": 0,
            "model": payload.get("model", "mock-model"),
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 800, "completion_tokens": 900, "total_tokens": 1700},
        })


def main() -> int:
    parser = argparse.ArgumentParser(description="假的 OpenAI 兼容服务（测试用）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8899)
    args = parser.parse_args()

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    print(f"mock LLM 就绪：http://{args.host}:{args.port}/v1", flush=True)
    try:
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
