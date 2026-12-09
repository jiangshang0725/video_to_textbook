# -*- coding: utf-8 -*-
"""路由：判断这是什么课、该用哪个模板、导出成什么格式。

结果写成 ``ai_input_package/route_result.json``，字段与参考项目一致：
    video_type / main_topic / sub_topic / recommended_export_type /
    template_id / need_images / need_code_cells / need_project_structure /
    confidence / reason

有 LLM 时问模型一次（便宜、准）；没有就走关键词启发式，保证离线也能跑。
"""

from __future__ import annotations

import json
import re

from .llm import LLMClient, LLMError
from .templates import DEFAULT_TEMPLATE, registry, template_for_video_type

VIDEO_TYPES = ("code", "theory", "software_operation", "paper_explanation",
               "math_derivation", "math_course", "physics_course", "politics_course",
               "detailed_lecture", "formula_course", "project_building", "other")
EXPORT_TYPES = ("markdown", "ipynb", "tex", "langchain_project", "langgraph_project")

ROUTE_PROMPT = """你是教学视频的内容分类器。请阅读素材摘要，判断这段视频属于哪一类，
并选择最合适的输出模板。只输出 JSON，不要输出任何解释。

可选 video_type：code / theory / software_operation / paper_explanation / math_derivation / math_course / physics_course / politics_course / detailed_lecture / formula_course / project_building / other
可选 export_type：{exports}
可选 template_id 及其用途：
{templates}

判断要点：
1. 理论课、论文讲解选 markdown_lesson，完整课堂笔记选 detailed_lecture_notes，政治课选 politics_course_markdown；
2. 讲代码、跑脚本、看终端、从零搭工程 → code 或 project_building + code_ipynb；
3. 数学推导、数学课程、物理课程分别选 math_derivation_tex / math_course_tex / physics_course_tex；
4. 讲软件操作、安装配置步骤 → software_manual_docx（输出图文操作手册 Markdown）；
5. 如果用户指定了导出格式，recommended_export_type 必须尊重用户指定。

输出 JSON 格式：
{{
  "video_type": "...",
  "main_topic": "一句话说清主题",
  "sub_topic": "细一点的主题",
  "recommended_export_type": "markdown/ipynb/tex",
  "template_id": "...",
  "need_images": true,
  "need_code_cells": false,
  "need_project_structure": false,
  "confidence": 0.0,
  "reason": "为什么这么选"
}}

素材摘要：
{summary}
用户指定导出格式：{export}
"""


def _flatten(index: dict, limit: int = 4000) -> str:
    parts = [f"标题：{index.get('title', '')}",
             f"时长：{index.get('duration_text', '')}",
             f"片段数：{index.get('segment_count', 0)}"]
    budget = limit
    for seg in index.get("segments", []):
        text = (seg.get("text") or "").replace("\n", " ")[:220]
        line = f"[{seg.get('start_text')}] {text}"
        if len(line) > budget:
            break
        parts.append(line)
        budget -= len(line)
    return "\n".join(parts)


def _templates_brief() -> str:
    lines = []
    for tid, meta in registry().items():
        if not meta.get("custom"):
            lines.append(f"- {tid}：{meta.get('description', '')}（导出 {meta.get('export_type', 'markdown')}）")
    return "\n".join(lines)


# ---------------------------------------------------------------- 启发式

_MATH_HINTS = ("公式", "推导", "定理", "证明", "积分", "微分", "导数", "矩阵", "概率",
               "傅里叶", "变换", "特征值", "收敛", "极限", "方程", "函数", "分布", "期望")
_CODE_HINTS = ("代码", "函数", "类", "import", "pip", "python", "运行", "报错", "调试",
               "接口", "api", "notebook", "脚本", "变量", "循环", "报错信息")
_PROJECT_HINTS = ("项目", "工程", "目录", "搭建", "部署", "脚手架", "架构", "模块化")
_SOFT_HINTS = ("设置", "界面", "点击", "菜单", "配置项", "安装", "插件", "面板")


def heuristic_route(index: dict, export: str = "auto") -> dict:
    text = (index.get("title", "") + " " +
            " ".join((seg.get("text") or "")[:400] for seg in index.get("segments", [])[:10]))
    scores = {
        "math_derivation": sum(text.count(w) for w in _MATH_HINTS),
        "code": sum(text.count(w) for w in _CODE_HINTS),
        "project_building": sum(text.count(w) for w in _PROJECT_HINTS),
        "software_operation": sum(text.count(w) for w in _SOFT_HINTS),
    }
    video_type = max(scores, key=lambda k: scores[k])
    if scores[video_type] < 3:
        video_type = "other"

    template_id = {
        "code": "code_ipynb",
        "project_building": "code_ipynb",
    }.get(video_type)
    if not template_id:
        # 讲解类视频统一出「讲解文档」（分章讲解稿）
        template_id = template_for_video_type(video_type) or DEFAULT_TEMPLATE

    return {
        "video_type": video_type,
        "main_topic": index.get("title", ""),
        "sub_topic": "",
        "recommended_export_type": "markdown" if export in ("auto", "") else export,
        "template_id": template_id,
        "need_images": True,
        "need_code_cells": video_type in ("code", "project_building"),
        "need_project_structure": video_type == "project_building",
        "confidence": 0.35,
        "reason": "按关键词打分（未调用大模型）：" + json.dumps(scores, ensure_ascii=False),
    }


# ---------------------------------------------------------------- 对外


def route(
    index: dict,
    *,
    llm: LLMClient | None = None,
    export: str = "auto",
    template_id: str | None = None,
    report=None,
    cancelled=None,
) -> dict:
    """返回并规范化路由结果。"""
    result: dict = {}
    if llm is not None:
        if report:
            report("report", 0.32, "路由：让模型判断视频类型与模板…")
        messages = [{"role": "user", "content": ROUTE_PROMPT.format(
            exports=", ".join(EXPORT_TYPES),
            templates=_templates_brief(),
            summary=_flatten(index),
            export=export,
        )}]
        try:
            result = (llm.chat_json(messages) if cancelled is None
                      else llm.chat_json(messages, cancelled=cancelled))
        except LLMError as exc:
            result = {}
            if report:
                report("report", 0.33, f"路由失败，改用关键词：{str(exc)[:60]}")
    if not result:
        result = heuristic_route(index, export)

    return normalise(result, export=export, template_id=template_id, index=index)


def normalise(result: dict, *, export: str = "auto", template_id: str | None = None,
              index: dict | None = None) -> dict:
    reg = registry()
    out = dict(result or {})

    video_type = str(out.get("video_type") or "other")
    if video_type not in VIDEO_TYPES:
        video_type = "other"
    out["video_type"] = video_type

    recommended = str(out.get("recommended_export_type") or "markdown")
    if export not in ("auto", ""):
        recommended = export
    if recommended not in EXPORT_TYPES:
        recommended = "markdown"
    out["recommended_export_type"] = recommended

    tid = (template_id if template_id not in (None, "", "auto")
           else str(out.get("template_id") or ""))
    if tid not in reg or (reg[tid].get("custom") and tid != template_id):
        tid = template_for_video_type(video_type)
    if tid not in reg:
        tid = DEFAULT_TEMPLATE
    if template_id in (None, "", "auto") and export not in ("", "auto"):
        if export in ("langchain_project", "langgraph_project"):
            tid = export
        elif export == "ipynb":
            tid = "code_ipynb"
        elif export == "tex":
            tid = ("physics_course_tex" if video_type == "physics_course" else
                   "math_derivation_tex" if video_type in ("math_derivation", "formula_course")
                   else "math_course_tex")
        elif export == "markdown" and reg[tid].get("export_type") != "markdown":
            tid = "math_course_markdown" if video_type in ("math_course", "math_derivation", "formula_course") else "markdown_lesson"
    out["template_id"] = tid

    meta = reg.get(tid, {})
    if not export or export == "auto":
        out["recommended_export_type"] = meta.get("export_type", recommended)

    out.setdefault("main_topic", (index or {}).get("title", ""))
    out.setdefault("sub_topic", "")
    out["need_images"] = bool(out.get("need_images", True))
    out["need_code_cells"] = meta.get("export_type") == "ipynb"
    out["need_project_structure"] = meta.get("export_type") in ("langchain_project", "langgraph_project")
    try:
        out["confidence"] = float(out.get("confidence") or 0.0)
    except (TypeError, ValueError):
        out["confidence"] = 0.0
    out["reason"] = str(out.get("reason") or "")
    return out


def route_json(route_result: dict) -> str:
    return json.dumps(route_result, ensure_ascii=False, indent=2)


def compact_route(route_result: dict) -> str:
    """给生成提示词用的精简路由描述。"""
    keys = ("video_type", "main_topic", "sub_topic", "recommended_export_type", "template_id")
    return json.dumps({k: route_result.get(k, "") for k in keys}, ensure_ascii=False, indent=2)


def _unused() -> None:  # pragma: no cover - 保留 re 供后续扩展
    re.purge()
