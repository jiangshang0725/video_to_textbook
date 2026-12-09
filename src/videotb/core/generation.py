# -*- coding: utf-8 -*-
"""生成：按模板把素材包喂给模型，产出 ``target_output/``。

两种模式：
- ``paged``（默认）**分页生成 + 代码装配**：逐页让模型写 2~5 句解说，代码按模板
  把「标题 / 截图 / 画面文字 / 解说」装配成小节，再由模型补写其余小节。
  弱模型也能做出图文对得上的讲义，不会退化成只有音频。
- ``doc`` 一次生成整篇：适合上下文大、写作能力强的模型（DeepSeek/GPT-4o 一类）。

两种模式都把原始输出存 ``_raw_generation.txt``；导出类型决定
``lesson.md`` / ``lesson.tex`` / ``lesson.ipynb``。
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import Cancelled, PipelineError, ReportFn
from .llm import LLMClient, LLMError
from .router import compact_route
from .templates import Template

TARGET_DIR = "target_output"
RAW_FILE = "_raw_generation.txt"
TARGET_FILES = {"markdown": "lesson.md", "tex": "lesson.tex",
                "ipynb": "lesson.ipynb", "project": "lesson.md"}
PROJECT_DIR = "generated_project"
DETAILED_TEMPLATE_ID = "detailed_lecture_notes"
SIGNED_SCALE_CUE = re.compile(
    r"(?:比如|例如)\s*[复附付]\s*(?P<magnitude>\d+(?:\.\d+)?)\s*[，,。\s]+"
    r".{0,28}?(?:反转方向|方向反转|方向反向).{0,24}?再按\s*(?P=magnitude)\s*倍", re.S
)

# 分章讲解型模板：产出走 lecture_doc 的装配器（不是逐页流水账）
LECTURE_TEMPLATE_ID = "lecture_document"


MANAGED_OUTPUTS = ("lesson.md", "lesson.tex", "lesson.pdf", "lesson.ipynb",
                   "_raw_generation.txt", "validation_report.json")


def prune_target_dir(out_dir: Path, keep: set[Path]) -> None:
    """成功后删除本轮没有重新生成的受管旧产物。"""
    out_dir = Path(out_dir)
    keep = {Path(p).resolve() for p in keep}

    def is_kept(path: Path) -> bool:
        path = path.resolve()
        return any(path == k or k in path.parents or path in k.parents for k in keep)

    for name in MANAGED_OUTPUTS:
        path = out_dir / name
        if path.exists() and not is_kept(path):
            try:
                path.unlink()
            except OSError:
                pass
    project = out_dir / PROJECT_DIR
    if project.is_dir() and not is_kept(project):
        shutil.rmtree(project, ignore_errors=True)


def target_dir(root: Path) -> Path:
    return Path(root) / TARGET_DIR


# ---------------------------------------------------------------- 素材压缩


def compact_index(index: dict, *, max_segments: int = 30,
                  max_chars_per_segment: int = 1500) -> tuple[dict, list[str]]:
    """压缩素材，返回 (压缩后的索引, 告警列表)。超长时宁可截断也不要报错。"""
    warnings: list[str] = []
    segments = index.get("segments", []) or []
    used = segments[:max(1, max_segments)]
    if len(used) < len(segments):
        warnings.append(f"素材较长，仅使用了前 {len(used)}/{len(segments)} 页；后半段需人工补看")

    compact_segments = []
    for seg in used:
        text = str(seg.get("text") or "").strip()
        clipped = text[:max_chars_per_segment]
        if len(clipped) < len(text):
            warnings.append(f"第 {seg.get('segment_id')} 段字幕过长，仅使用前 {len(clipped)} 字")
        image = seg.get("image") or ""
        compact_segments.append({
            "page": seg.get("segment_id"),
            "time": f"{seg.get('start_text')} - {seg.get('end_text')}",
            "page_title": seg.get("title_hint") or "",
            # 这一页的主图：正文里必须引用它
            "page_image": f"frames/{image}" if image else "",
            "screen_text": (seg.get("screen_text") or "")[:600],
            "speech": clipped,
            "other_frames": [
                f"frames/{f.get('name')}" for f in (seg.get("frames") or [])
                if f.get("name") and f.get("name") != image
            ][:3],
        })

    compact = {
        "title": index.get("title", ""),
        "duration_text": index.get("duration_text", ""),
        "segmentation": index.get("segmentation", "page"),
        "page_count": len(compact_segments),
        "frame_count": index.get("frame_count", 0),
        "segments": compact_segments,
    }
    return compact, warnings


def narration_index(index: dict, *, max_chars: int) -> dict:
    segments = index.get("segments") or []
    if not segments:
        return index
    windows: list[list[dict]] = []
    group: list[dict] = []
    char_count = 0
    for segment in segments:
        length = len(segment.get("text") or "")
        if group and (segment["end"] - group[0]["start"] > 120 or char_count + length + 2 > max_chars):
            windows.append(group)
            group = []
            char_count = 0
        char_count += length + (2 if group else 0)
        group.append(segment)
    windows.append(group)

    speech = "\n\n".join(segment.get("text") or "" for segment in segments)
    verified_magnitudes = {match.group("magnitude") for match in SIGNED_SCALE_CUE.finditer(speech)}
    replacements = {magnitude: re.compile(r"(比如|例如|或|乘以)\s*[复附付]\s*"
                                           rf"{re.escape(magnitude)}(?![\d.])")
                    for magnitude in sorted(verified_magnitudes)}
    combined = []
    for number, group in enumerate(windows, start=1):
        first, last = group[0], group[-1]
        start, end = first["start"], last["end"]
        midpoint = (start + end) / 2
        illustrated = [segment for segment in group if segment.get("image")
                       and start <= _seconds(segment.get("image_time") or segment["start_text"]) < end]
        representative = min(illustrated, key=lambda segment: abs(
            _seconds(segment.get("image_time") or segment["start_text"]) - midpoint), default=first)
        text = "\n\n".join(segment.get("text") or "" for segment in group).strip()
        for magnitude, pattern in replacements.items():
            text = re.sub(rf"(?:复数|附属|付数)(?=[\s，,。]*(?:比如|例如)\s*[复附付]\s*"
                          rf"{re.escape(magnitude)}(?![\d.]))", "负数", text)
            text = pattern.sub(lambda match: f"{match.group(1)}负{magnitude}", text)
        combined.append({**representative, "segment_id": number,
                         "start": start, "start_text": first["start_text"],
                         "end": end, "end_text": last["end_text"],
                         "image": representative.get("image", "") if illustrated else "",
                         "text": text})
    return {**index, "segments": combined, "segment_count": len(combined), "segmentation": "narration"}


# ---------------------------------------------------------------- 提示词


def build_messages(template: Template, route_result: dict, index: dict,
                   *, max_segments: int = 30, max_chars_per_segment: int = 1500
                   ) -> tuple[list[dict], list[str], str]:
    compact, warnings = compact_index(index, max_segments=max_segments,
                                      max_chars_per_segment=max_chars_per_segment)
    materials_text = json.dumps(compact, ensure_ascii=False, indent=1)
    messages = template.render(compact_route(route_result), materials_text)
    return messages, warnings, materials_text


def _narration_evidence(segment: dict, title: str, llm: LLMClient, *, max_tokens: int, cancelled=None) -> str:
    messages = [
        {"role": "system", "content": "你是教材的例题校对员。你的交付物是一张有证据的数值与步骤清单。"},
        {"role": "user", "content": (
            "校对这一小段字幕。最多提取三个不同的算例、公式演示或操作步骤，每条写完整输入、过程和输出。"
            "同一例子只写一次。如果只有概念讲解，写“无独立算例”。检查以下常见问题：\n"
            "1. 字幕断在数字中间时，把前后短句拼起来。用阿拉伯数字写出完整坐标或参数，"
            "并用随后描述的移动、运算或结果交叉检查。\n"
            "2. 用动作验证符号：在实数数轴上，向左或向下的位移用负数表示；"
            "实向量缩放后方向反转时，系数是负数。字幕同音的“复”“腹”“幅”要根据数值和动作核对。"
            "有证据时直接写出带负号的数值。\n"
            "3. 少一个输入或结果也要说明缺哪一项。只写可从素材核实的算例，不自行添加数字。\n\n"
            f"课程：{title}\n本段时间：{segment['time']}\n字幕：\n{segment['speech']}\n"
            f"画面文字：{segment['screen_text']}"
        )},
    ]
    return llm.chat(messages, max_tokens=min(max_tokens, 380), temperature=0.0, cancelled=cancelled).strip()


def _audit_narration_examples(text: str, materials: str, llm: LLMClient, *, max_tokens: int,
                              cancelled=None) -> tuple[str, int]:
    lines = text.splitlines()
    candidates = {number: line for number, line in enumerate(lines)
                  if not line.lstrip().startswith(("#", "![")) and re.search(r"\d", line)
                  and re.search(r"例|算|乘|坐标|参数|方程|代入|结果|得到", line)}
    if not candidates:
        return text, 0
    messages = [
        {"role": "system", "content": "你是教材事实校对员。只根据视频素材修订稿件里有问题的数值例子。"},
        {"role": "user", "content": (
            "找出数字、坐标或计算结果虽看似合理、却没有出现在视频素材中的例子。"
            "把完整例子与对应素材核对。不同例子的输入不能混用。视频只说对某向量或量执行操作时，"
            "用一般变量和符号表达其结果，删除稿件自行补的具体输入与输出。"
            "确认由素材支持的例子原样保留，尤其是可以从连续短字幕逐步复原的算式。"
            "只输出 JSON 对象，格式为 {\"edits\": [{\"line\": 行号, \"replacement\": \"替换后的完整单行\"}]}。"
            "没有错误时输出空数组。保留 Markdown 的列表标记。不要变动标题和时间戳。\n\n"
            f"原素材：\n{materials}\n\n待核对稿件行：\n{json.dumps(candidates, ensure_ascii=False)}"
        )},
    ]
    raw = llm.chat(messages, json_mode=True, temperature=0.0,
                   max_tokens=min(max_tokens, 1200), cancelled=cancelled)
    try:
        result = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LLMError("数值例题复核未返回有效 JSON") from exc
    if not isinstance(result, dict) or not isinstance(result.get("edits"), list):
        raise LLMError("数值例题复核缺少修订清单")
    applied = set()
    for edit in result["edits"]:
        if not isinstance(edit, dict) or type(edit.get("line")) is not int:
            continue
        number = edit["line"]
        replacement = edit.get("replacement")
        if (number in candidates and number not in applied and isinstance(replacement, str)
                and replacement.strip() and len(replacement.splitlines()) == 1
                and not replacement.lstrip().startswith(("#", "![")) and replacement != lines[number]):
            lines[number] = replacement
            applied.add(number)
    return ("\n".join(lines) if applied else text), len(applied)


# ---------------------------------------------------------------- 导出转换


def to_notebook(text: str) -> dict:
    """把「Markdown + 代码围栏」转成 nbformat 4 的 notebook。

    两种输入都能吃：
    - 模型按模板要求用 ``<!-- cell -->`` 分隔单元；
    - 模型只给了普通 Markdown —— 那就按围栏代码块切开，代码进 code cell，其余进 markdown cell。
    """
    cells: list[dict] = []
    blocks = re.split(r"<!--\s*cell\s*-->", text or "")
    for block in blocks:
        block = block.strip("\n")
        if not block.strip():
            continue

        # 整个块就是一个代码围栏 → 直接一个代码单元
        single = re.fullmatch(r"```([A-Za-z0-9_+-]*)\n([\s\S]*?)```\s*", block)
        if single and single.group(1).lower() in ("python", "py", "python3", ""):
            cells.append(_code_cell(single.group(2).rstrip("\n")))
            continue

        # 混排：按围栏切，python 围栏 → 代码单元，其余 → markdown 单元
        pos = 0
        for match in re.finditer(r"```([A-Za-z0-9_+-]*)\n([\s\S]*?)```", block):
            before = block[pos:match.start()].strip("\n")
            if before.strip():
                cells.append(_markdown_cell(before))
            lang = (match.group(1) or "").lower()
            body = match.group(2).rstrip("\n")
            if lang in ("python", "py", "python3", "ipython", ""):
                cells.append(_code_cell(body))
            else:
                cells.append(_markdown_cell(f"```{lang}\n{body}\n```"))
            pos = match.end()
        tail = block[pos:].strip("\n")
        if tail.strip():
            cells.append(_markdown_cell(tail))

    if not cells:
        cells = [_markdown_cell(text or "（模型没有返回内容）")]
    return {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.12"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def _source_lines(text: str) -> list[str]:
    lines = text.split("\n")
    return [line + "\n" for line in lines[:-1]] + ([lines[-1]] if lines[-1] else [])


def _code_cell(code: str) -> dict:
    return {"cell_type": "code", "execution_count": None, "metadata": {},
            "outputs": [], "source": _source_lines(code)}


def _markdown_cell(text: str) -> dict:
    return {"cell_type": "markdown", "metadata": {}, "source": _source_lines(text)}


def md_to_notebook(markdown: str) -> dict:
    """整篇 Markdown → notebook，按二级标题切成多个单元。

    讲义没有代码围栏，直接走 ``to_notebook`` 会得到一整格 —— 阅读体验很差。
    这里先按 ``## `` 切段，每段再交给 ``to_notebook``（段内的代码围栏仍会变成代码单元）。
    """
    text = (markdown or "").replace("\r\n", "\n").strip("\n")
    if not text:
        return to_notebook("（空文档）")
    sections = re.split(r"(?m)^(?=## )", text)
    cells: list[dict] = []
    for section in sections:
        if not section.strip():
            continue
        cells.extend(to_notebook(section)["cells"])
    if not cells:
        cells = [_markdown_cell(text)]
    return {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.12"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def write_notebook(md_text: str, out_dir: Path, *, native: bool = False) -> dict:
    """把最终 Markdown 落成 ``lesson.ipynb``，返回 artifact 描述。"""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "lesson.ipynb"
    notebook = _as_notebook(md_text) if native else md_to_notebook(md_text)
    path.write_text(json.dumps(notebook, ensure_ascii=False, indent=1), encoding="utf-8")
    return {"kind": "ipynb", "path": str(path), "cells": len(notebook["cells"])}



def normalize_image_paths(text: str) -> str:
    return re.sub(r"(!\[[^\]]*\]\()(?:(?:\./)?frames/)", r"\1../frames/", text)


def clean_markdown(text: str) -> str:
    """去掉模型爱加的客套开场与整体包围的代码围栏。"""
    text = (text or "").strip()
    wrapper = re.fullmatch(r"```(?:markdown|md)\s*\n([\s\S]*)\n```", text)
    if wrapper:
        text = wrapper.group(1)
    lines = text.split("\n")
    # 只去掉明显的短客套句；不要误删正文里合法的「以下是……」标题。
    while lines:
        first = lines[0].strip()
        if (not re.match(r"^(好的|当然|Sure|Here)[，,。！!：:]?$", first)
                and not (len(first) <= 80 and re.match(
                    r"^(以下是|下面是|这是|根据你|(好的|当然)[，,：:]\s*(以下是|下面是|这是))", first))):
            break
        next_nonempty = next((line.strip() for line in lines[1:] if line.strip()), "")
        if next_nonempty and not next_nonempty.startswith("#"):
            break
        lines.pop(0)
    while lines and not lines[0].strip():
        lines.pop(0)
    return normalize_image_paths("\n".join(lines).strip())


# ---------------------------------------------------------------- 主流程


def generate(
    root: Path,
    index: dict,
    route_result: dict,
    template: Template,
    llm: LLMClient | None,
    *,
    mode: str = "paged",
    workers: int = 2,
    page_tokens: int = 420,
    temperature: float = 0.25,
    thinking_off: bool = False,
    overview_call: bool = True,
    max_segments: int = 30,
    max_chars_per_segment: int = 1500,
    max_tokens: int = 6000,
    pdf: bool = True,
    export_pref: str = "",
    defer_derivatives: bool = False,
    report: ReportFn | None = None,
    cancelled=None,
) -> dict:
    """生成 target_output，返回 {dir, target_path, raw_path, export_type, warnings}。

    ``export_pref`` 是用户在界面上选的导出格式（auto/markdown/ipynb/tex）。
    模板的 ``canonical_export`` 决定「怎么生成」，``export_pref`` 决定「交付什么」：
    模板是 Markdown 型而用户要 tex 时，结局是 md 源文件 + LaTeX + PDF，
    并且 ``export_type`` 如实报成 ``tex``（不能一边选了 PDF 一边回你 markdown）。
    """
    out_dir = target_dir(root)
    out_dir.mkdir(parents=True, exist_ok=True)
    # 先不删除旧产物：本轮成功后才清理未再生成的旧文件，失败时可保留上一版。
    # 落盘形态由模板声明决定（tex / ipynb / markdown / project），路由结果只做展示
    export_type = template.canonical_export
    if export_type not in TARGET_FILES:
        export_type = "markdown"
    target_path = out_dir / TARGET_FILES[export_type]
    raw_path = out_dir / RAW_FILE

    pref = str(export_pref or "").strip().lower()
    # 用户明确要 LaTeX/PDF 或 Notebook：markdown 只是源，交付物换成对应的格式
    want_tex = pref == "tex" and export_type == "markdown"
    want_ipynb = pref == "ipynb" and export_type == "markdown"
    deliverable_type = "ipynb" if want_ipynb else ("tex" if want_tex else export_type)
    export_note = ""
    if (pref and pref not in ("auto", "markdown") and not want_tex and not want_ipynb
            and pref != export_type):
        export_note = (f"模板 {template.template_id} 只能产出 {export_type}，"
                       f"已忽略导出选项「{pref}」")

    def say(frac: float, msg: str) -> None:
        if report:
            report("report", max(0.0, min(1.0, frac)), msg)

    # 分章讲解装配：结构由代码给（目录/编号/章末板书图/索引表），内容由模型写
    assembled_meta: dict = {}
    assembled = template.template_id == LECTURE_TEMPLATE_ID and export_type == "markdown"
    if assembled:
        from .lecture_doc import build as build_lecture  # noqa: PLC0415 - 避免循环导入

        say(0.40, f"讲解文档装配：{index.get('segment_count', 0)} 页 → 分章讲解"
                  f"（{'模型撰写' if llm else '离线拼装'}）")
        text, warnings, assembled_meta = build_lecture(
            index, route_result, llm,
            workers=workers, page_tokens=page_tokens, temperature=temperature,
            thinking_off=thinking_off, overview_call=overview_call,
            export_label=_export_label(want_tex, pdf, want_ipynb),
            now=index.get("generated_at") or stamp(), progress=say, cancelled=cancelled)
        raw_path.write_text(text, encoding="utf-8")
        say(0.86, f"装配完成：{assembled_meta.get('chapters', 0)} 章 / {len(text)} 字"
                  f" → {TARGET_FILES[export_type]}")
    elif llm is None:
        text, warnings = offline_document(index, template, route_result)
        raw_path.write_text(text, encoding="utf-8")
        say(0.85, "本地规则整理完成（未调用大模型）")
    elif mode == "paged" and export_type == "markdown":
        say(0.40, f"分页生成：{index.get('segment_count', 0)} 页，模板 {template.template_id}")
        text, warnings = paged_document(
            index, template, route_result, llm,
            workers=workers, page_tokens=page_tokens, temperature=temperature,
            thinking_off=thinking_off, overview_call=overview_call,
            report=report, cancelled=cancelled)
        raw_path.write_text(text, encoding="utf-8")
        say(0.86, f"装配完成：{len(text)} 字 → {TARGET_FILES[export_type]}")
    else:
        messages, warnings, materials = build_messages(
            template, route_result, index,
            max_segments=max_segments, max_chars_per_segment=max_chars_per_segment)
        verify_examples = index.get("segmentation") == "narration" and index["segment_count"] <= 8
        if verify_examples:
            say(0.40, "按字幕核对术语、数字和例题…")
            compact = json.loads(materials)
            notes = []
            for segment in compact["segments"]:
                try:
                    evidence = _narration_evidence(segment, compact["title"], llm,
                                                   max_tokens=max_tokens, cancelled=cancelled)
                except LLMError as exc:
                    warnings.append(f"例题核对未完成，使用原字幕成文：{exc}")
                    break
                if evidence and evidence != "无独立算例":
                    notes.append(f"{segment['time']}\n{evidence}")
            if notes:
                messages[-1]["content"] += ("\n\n下面是算例和操作核对清单。把清单里有据的例子完整写进"
                                            "对应段落，至少保留所有输入、计算或操作步骤与结果。"
                                            "如果术语或符号在原字幕中是同音错字，使用核对后的写法。\n"
                                            + "\n\n".join(notes))
        say(0.42, f"生成中：模板 {template.template_id} · 导出 {export_type}")
        try:
            raw = llm.chat(messages, max_tokens=max_tokens, cancelled=cancelled)
        except Cancelled:
            raise
        except LLMError as exc:
            raise PipelineError(f"生成失败：{exc}") from exc
        raw_path.write_text(raw, encoding="utf-8")
        text = raw
        say(0.80, f"模型返回 {len(raw)} 字，转为 {TARGET_FILES[export_type]}")
        if verify_examples:
            say(0.81, "复核正文里的数值和计算例子…")
            try:
                text, revision_count = _audit_narration_examples(raw, materials, llm,
                                                                  max_tokens=max_tokens, cancelled=cancelled)
            except LLMError as exc:
                warnings.append(f"数值例题复核未完成：{exc}")
            else:
                if revision_count:
                    warnings.append(f"根据原素材核对并修订了 {revision_count} 处数值或例题")

    # ── 落盘：按模板声明的形态产出，其余格式尽量派生 ──────────
    if export_note:
        warnings.append(export_note)
    from .exporters import compile_tex, md_to_tex, parse_file_blocks, write_project_tree  # noqa: PLC0415

    artifacts: list[dict] = []
    md_text = ""
    native_tex = False

    if export_type == "tex":
        # tex 模板要的是 LaTeX 原文，直接落 lesson.tex
        tex_text = clean_tex(text)
        native_tex = _looks_like_tex(tex_text)
        if not native_tex:
            # 模型（或离线规则整理）给的是 Markdown：直接写进 .tex 就是一份坏文件，
            # 校验会报「缺少 \documentclass」，用户拿到手也编不了。这里转成真正的 LaTeX。
            title = index.get("title") or template.name
            # 图片已经写成 ../frames/… 的不要再补一层前缀，否则路径翻倍
            prefix = "../"
            tex_text = md_to_tex(tex_text, title=title,
                                 author=f"视频讲义 · {template.name}",
                                 image_prefix=prefix)
            warnings.append("内容不是 LaTeX 源码（多半是离线整理或模型返回了 Markdown），"
                            "已自动转换为 LaTeX 结构")
        target_path.write_text(tex_text, encoding="utf-8")
        artifacts.append({"kind": "tex", "path": str(target_path)})
        if pdf and not defer_derivatives and native_tex:
            warnings.append("模型返回的 LaTeX 源码需要先审阅，已跳过自动 PDF 编译")
        if pdf and not defer_derivatives and not native_tex:
            pdf_path, log = compile_tex(target_path)
            if pdf_path:
                artifacts.append({"kind": "pdf", "path": str(pdf_path)})
                say(0.89, f"PDF：{pdf_path.name}（{pdf_path.stat().st_size / 1024:.0f} KB）")
            else:
                warnings.append(f"PDF 编译未成功：{log.strip()[-200:] or '未知原因'}")
    else:
        md_text = clean_markdown(text)
        # 结构对齐：补得出真内容的小节才补，空壳小节直接删（否则文末全是空标题和占位符）
        added: list[str] = []
        skipped: list[str] = []
        dropped: list[str] = []
        if export_type == "markdown" and not template.custom:
            md_text, added, skipped = ensure_sections(md_text, template, index)
            cleaned, dropped = strip_empty_sections(md_text)
            if dropped and len(cleaned.strip()) < 400:
                # 素材本身就少得可怜：全删就只剩标题了，宁可留着结构让人补
                warnings.append("空小节较多但正文太短，已保留骨架，请人工补充内容")
                dropped = []
            else:
                md_text = cleaned
            if added:
                warnings.append("补齐缺失小节：" + "、".join(added))
            if dropped:
                warnings.append("已删除空小节：" + "、".join(dropped))
            skipped = sorted(set(skipped) | set(dropped))
            if skipped:
                warnings.append("素材不足、本次未写的小节：" + "、".join(skipped))
        assembled_meta["skipped_sections"] = skipped
        lesson_md = out_dir / "lesson.md"
        lesson_md.write_text(md_text, encoding="utf-8")
        artifacts.insert(0, {"kind": "markdown", "path": str(lesson_md)})
        if want_ipynb and not defer_derivatives:
            notebook_artifact = write_notebook(md_text, out_dir)
            artifacts.append(notebook_artifact)
            say(0.86, f"Notebook：lesson.ipynb（{notebook_artifact['cells']} 个单元）")

    if export_type == "project":
        files = parse_file_blocks(text)
        if files:
            tree = write_project_tree(out_dir / PROJECT_DIR, files)
            artifacts.append({"kind": "project", "path": str(out_dir / PROJECT_DIR),
                              "files": tree})
            say(0.88, f"工程树：{len(tree)} 个文件 → {PROJECT_DIR}/")
        else:
            if template.custom:
                raise PipelineError('模型未按工程模板输出 <file path="..."> 文件块')
            warnings.append('模型没有输出 <file path="..."> 文件块，generated_project 为空')
        target_path = out_dir / "lesson.md"

    elif export_type == "ipynb":
        notebook = _as_notebook(text)
        target_path.write_text(json.dumps(notebook, ensure_ascii=False, indent=1), encoding="utf-8")
        artifacts.append({"kind": "ipynb", "path": str(target_path)})

    elif export_type == "markdown" and (pdf or want_tex) and not want_ipynb and not defer_derivatives:
        derived, derive_warnings = write_derived(
            md_text, out_dir,
            index.get("title") or template.name,
            author=f"视频讲义 · {template.name}", pdf=pdf)
        artifacts.extend(derived)
        warnings.extend(derive_warnings)
        if pdf and any(a["kind"] == "pdf" for a in derived):
            pdf_name = next(a["path"] for a in derived if a["kind"] == "pdf")
            say(0.89, f"PDF：{Path(pdf_name).name}"
                      f"（{Path(pdf_name).stat().st_size / 1024:.0f} KB）")
        elif want_tex:
            warnings.append("按选择导出了 LaTeX，但没有要求编译 PDF（--no-pdf）")

    if not target_path.exists():
        target_path = out_dir / "lesson.md"

    if not raw_path.exists():
        raw_path.write_text(text, encoding="utf-8")

    keep = {target_path, raw_path}
    keep.update(Path(a["path"]) for a in artifacts if a.get("path"))
    prune_target_dir(out_dir, keep)

    if report:
        report("report", 0.9, f"产物：{target_path.relative_to(root).as_posix()}"
                              f"（{target_path.stat().st_size / 1024:.0f} KB）"
                              f" ＋ {len(artifacts) - 1} 个派生文件")
    notebook_path = next((a["path"] for a in artifacts if a.get("kind") == "ipynb"), "")
    return {"dir": out_dir, "target_path": target_path, "raw_path": raw_path,
            "export_type": deliverable_type, "export_pref": pref or "auto",
            "hidden_export_type": export_type, "native_tex": native_tex, "warnings": warnings,
            "notebook": notebook_path,
            "artifacts": artifacts, "assembled": assembled, "meta": assembled_meta}


def write_derived(md_text: str, out_dir: Path, title: str, *, pdf: bool = True,
                  author: str = "视频讲义") -> tuple[list[dict], list[str]]:
    """Markdown → ``lesson.tex``（按需再编 ``lesson.pdf``），返回 (产物, 告警)。

    单独抽出来是为了「修稿之后再派生一次」：报告流程可能在 md 上补小节、删空壳、
    删坏图引用，tex/pdf 必须跟着重出，否则交付的 PDF 和 md 不是同一份东西。
    """
    from .exporters import compile_tex, md_to_tex  # noqa: PLC0415

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)   # 调用方没建目录时别在写文件这步炸掉
    artifacts: list[dict] = []
    warnings: list[str] = []
    # 讲解文档里的图片已经是相对 lesson.md 的 ../frames/…，不能再补前缀
    prefix = "../"
    tex = md_to_tex(md_text, title=title, author=author, image_prefix=prefix)
    tex_path = out_dir / "lesson.tex"
    tex_path.write_text(tex, encoding="utf-8")
    artifacts.append({"kind": "tex", "path": str(tex_path)})
    if pdf:
        pdf_path, log = compile_tex(tex_path)
        if pdf_path:
            artifacts.append({"kind": "pdf", "path": str(pdf_path)})
        else:
            warnings.append(f"PDF 编译未成功：{log.strip()[-200:] or '未知原因'}")
    return artifacts, warnings


def _as_notebook(text: str) -> dict:
    """迁移过来的 code_ipynb 模板要求模型直接输出 ipynb JSON，这里两种都吃。"""
    raw = (text or "").strip()
    raw = re.sub(r"^```(?:json)?\s*\n", "", raw)
    raw = re.sub(r"\n```\s*$", "", raw)
    try:
        data = json.loads(raw)
        if isinstance(data, dict) and isinstance(data.get("cells"), list):
            data.setdefault("metadata", {
                "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
                "language_info": {"name": "python", "version": "3.12"},
            })
            data.setdefault("nbformat", 4)
            data.setdefault("nbformat_minor", 5)
            return data
    except (json.JSONDecodeError, ValueError):
        pass
    return to_notebook(text)


def clean_tex(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"^```(?:latex|tex)\s*\n", "", text)
    text = re.sub(r"\n```\s*$", "", text)
    return text + "\n"


def _looks_like_tex(text: str) -> bool:
    """判断一段输出到底是不是 LaTeX 源码（还是 Markdown 冒充的）。"""
    body = text or ""
    return "\\documentclass" in body or "\\begin{document}" in body


# ---------------------------------------------------------------- 本地降级


def offline_document(index: dict, template: Template, route_result: dict) -> tuple[str, list[str]]:
    """没有大模型时，仍按模板骨架产出文档，保证格式一致、可继续手工加工。"""
    title = index.get("title") or "课程讲义"
    sections = template.required_sections or [
        "一、课程信息", "二、整体内容概览", "三、分段详细讲解", "四、关键知识点汇总"]
    lines = [f"# {title}", ""]
    lines += [f"> 生成方式：本地规则整理（未调用大模型）｜ 模板：{template.name}"
              f"（{template.template_id}）｜ 视频类型：{route_result.get('video_type', '')}", ""]

    for name in sections:
        lines += [f"## {name}", ""]
        if "课程信息" in name:
            lines += [
                f"- 时长：{index.get('duration_text', '')}",
                f"- 片段：{index.get('segment_count', 0)} 段 ｜ 截图：{index.get('frame_count', 0)} 张",
                "- 说明：以下内容由字幕按时间分段整理，未做语义改写。", ""]
        elif "概览" in name:
            lines += [f"- 视频共 {index.get('segment_count', 0)} 个片段，"
                      f"覆盖 {index.get('duration_text', '')}。", ""]
        elif "分段" in name or "推导" in name or "步骤" in name:
            for seg in index.get("segments", []):
                title = f"{seg.get('start_text')} - {seg.get('end_text')}"
                if seg.get("title_hint"):
                    title += f" ｜ {seg['title_hint']}"
                lines += [f"### {title}", ""]
                if seg.get("image"):
                    caption = _alt(seg.get("title_hint"), f"{seg.get('image_time', '')} 画面")
                    lines += [f"![图{seg['segment_id']}：{caption}](frames/{seg['image']})", ""]
                for paragraph in str(seg.get("text") or "").split("\n\n"):
                    if paragraph.strip():
                        lines += [paragraph.strip(), ""]
                for f in (seg.get("frames") or [])[:2]:
                    lines += [f"![{f.get('time_text')} 画面](frames/{f.get('name')})", ""]
                    if f.get("screen_text"):
                        lines += [f"> 画面文字：{f['screen_text'][:120]}", ""]
        elif "知识点" in name or "符号" in name:
            words: list[str] = []
            for seg in index.get("segments", []):
                for term in re.findall(r"[A-Za-z][A-Za-z0-9_.+-]{2,}|[\u4e00-\u9fff]{2,8}", str(seg.get("text") or ""))[:6]:
                    if term not in words:
                        words.append(term)
                if len(words) > 24:
                    break
            lines += [f"- {w}" for w in words[:24]] or ["（视频未展开）"]
            lines.append("")
        elif "复习" in name:
            lines += [f"- {seg.get('start_text')}：{str(seg.get('text') or '')[:40]}"
                      for seg in index.get("segments", [])[:12]] or ["（视频未展开）"]
            lines.append("")
        else:
            lines += ["（视频未展开）", ""]

    warnings = ["未接入大模型：本文件是规则化整理，只保证结构与分段，未做语义改写。"]
    return "\n".join(lines).rstrip() + "\n", warnings


REPAIR_PROMPT = """你上一次的输出没有通过结构检查。请**重新输出完整正文**，并修好下面这些问题：

{errors}

要求：
1. 保持原来的结构与小节标题，不要删减内容，只修问题。
2. 图片只能引用素材里出现过的文件名（形如 frames/frame_0001_000000s.jpg），
   不确定的图就不要引用，宁可少图。
3. 时间戳必须真实出现在正文里，格式 HH:MM:SS。
4. 直接输出 Markdown 正文，不要解释、不要输出 JSON、不要客套话。

原始输出：
```markdown
{raw}
```
"""


def repair(
    raw: str,
    errors: list[str],
    template: Template,
    route_result: dict,
    llm: LLMClient,
    *,
    max_tokens: int = 6000,
    cancelled=None,
) -> str:
    """让模型按校验错误重写一次（只修问题，不重写内容）。"""
    prompt = REPAIR_PROMPT.format(
        errors="\n".join(f"- {e}" for e in errors[:12]),
        raw=(raw or "")[:12000],
    )
    messages = [
        {"role": "system", "content": template.system_prompt or "你是严谨的教材编辑。"},
        {"role": "user", "content": prompt},
    ]
    return llm.chat(messages, max_tokens=max_tokens, temperature=0.1, cancelled=cancelled)


RANGE_RE = re.compile(r"(\d{1,2}:\d{2}:\d{2})\s*[-–—~至]\s*(\d{1,2}:\d{2}:\d{2})")


def _seconds(stamp: str) -> int:
    parts = [int(p) for p in stamp.split(":")]
    while len(parts) < 3:
        parts.insert(0, 0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


EMPTY_BODY = re.compile(
    r"^(?:[-*]\s*)?（[^）]*(?:没有|未展开|无对应|待补|不足)[^）]*）$|^(?:[-*]\s*)?（无）$|^1\.\s*（无）$"
)
APPENDIX_HEAD = re.compile(r"^#{2,3}\s*(附|附录)")


def _insert_before_appendix(text: str, block: str) -> str:
    """把补出来的小节插在附录之前，别让「附：分页图示」卡在正文中间。"""
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if APPENDIX_HEAD.match(line.strip()):
            head = "\n".join(lines[:i]).rstrip()
            tail = "\n".join(lines[i:]).strip("\n")
            return (f"{head}\n\n{block.strip()}\n\n{tail}\n" if tail
                    else f"{head}\n\n{block.strip()}\n")
    return text.rstrip() + "\n\n" + block.strip() + "\n"


def ensure_sections(text: str, template: Template,
                    index: dict) -> tuple[str, list[str], list[str]]:
    """模型漏掉模板要求的小节时按素材补；**补不出真内容的小节宁可不写**。

    返回 (新文本, 已补小节, 跳过小节)。跳过的小节不要塞「（素材里没有对应内容）」
    这种占位——那只会让文档尾部堆一堆空白标题和错误提示。
    """
    added: list[str] = []
    skipped: list[str] = []
    segments = index.get("segments") or []
    for name in template.required_sections:
        if name.lstrip("# ").strip() in text:
            continue
        body: list[str] = []
        if any(k in name for k in ("课程信息", "说明")):
            body = [f"- 时长：{index.get('duration_text', '')}",
                    f"- 页数：{len(segments)} ｜ 截图：{index.get('frame_count', 0)} 张"]
        elif any(k in name for k in ("概览", "大纲", "目录")) and segments:
            body = [f"- {seg.get('start_text')} ｜ {(seg.get('title_hint') or '')[:40]}"
                    for seg in segments[:24]]
        elif any(k in name for k in ("知识点", "汇总", "符号", "要点")) and segments:
            body = [f"- {seg.get('start_text')}：{(seg.get('title_hint') or '')[:50]}"
                    for seg in segments[:20]]
        # 复习/练习/总结/例题/易错点这类：拿字幕原话硬凑只会产出废话，直接跳过
        if not body:
            skipped.append(name)
            continue
        block = "\n".join([f"## {name}", ""] + body + [""])
        text = _insert_before_appendix(text, block)
        added.append(name)
    return text, added, skipped


def section_lines(lines: list[str]) -> list[int]:
    """真正的二级小节起始行号（代码块里的 ``## `` 是注释，不算）。"""
    starts: list[int] = []
    in_code = False
    for index, line in enumerate(lines):
        if line.strip().startswith("```"):
            in_code = not in_code
            continue
        if not in_code and line.startswith("## "):
            starts.append(index)
    return starts


def strip_empty_sections(text: str) -> tuple[str, list[str]]:
    """删掉只有占位符/空白的二级小节（含紧随其后、无意义的分隔线）。

    模型偶尔会写「## 六、例题讲解\\n\\n（素材里没有对应内容）」，
    或场景代码补齐时留下空壳；这些标题留在文末只会让人以为出了错。
    """
    lines = text.split("\n")
    starts = section_lines(lines)
    drop_ranges: list[tuple[int, int]] = []
    dropped: list[str] = []
    for pos, start in enumerate(starts):
        end = starts[pos + 1] if pos + 1 < len(starts) else len(lines)
        body = lines[start + 1:end]
        meaningful = [ln for ln in body
                      if ln.strip() and not EMPTY_BODY.match(ln.strip())
                      and not re.fullmatch(r"[-*_]{3,}", ln.strip())]
        if not meaningful:
            drop_ranges.append((start, end))
            dropped.append(lines[start][3:].strip())
    if not drop_ranges:
        return text, []
    out: list[str] = []
    index = 0
    for start, end in drop_ranges:
        out.extend(lines[index:start])
        index = end
    out.extend(lines[index:])
    new_text = re.sub(r"\n{3,}", "\n\n", "\n".join(out)).rstrip() + "\n"
    return new_text, dropped


def ensure_figures(text: str, index: dict, *, timed_only: bool = False) -> tuple[str, int, int]:
    """模型漏图时的确定性兜底：按页把主图补进正文。

    优先按「时间区间重叠」找对应小节（模型写的小节标题通常带 ``00:00:00 - 00:02:00``），
    找不到再退回时间戳精确匹配，最后才收进附录。
    同一张截图只会出现一次（多页共用一个代表帧时不再重复堆到附录）。
    返回 (新文本, 插入到正文的图数, 收到附录的图数)。
    """
    used = set(re.findall(r"\]\(\s*(?:\.\.?/)*frames/([^)\s]+)\s*\)", text))
    missing: list[dict] = []
    seen_images = set(used)
    for seg in (index.get("segments") or []):
        image = seg.get("image")
        if not image or image in seen_images:
            continue
        seen_images.add(image)
        missing.append(seg)
    if not missing:
        return text, 0, 0

    lines = text.split("\n")
    headings: list[tuple[int, int, int]] = []      # (行号, 起秒, 止秒)
    for i, line in enumerate(lines):
        if not line.startswith("#"):
            continue
        found = RANGE_RE.search(line)
        if found:
            headings.append((i, _seconds(found.group(1)), _seconds(found.group(2))))
        elif not timed_only:
            single = re.search(r"\d{1,2}:\d{2}:\d{2}", line)
            if single:
                sec = _seconds(single.group(0))
                headings.append((i, sec, sec + 60))

    def figure_block(seg: dict) -> list[str]:
        caption = _alt(seg.get("title_hint"), f"{seg.get('image_time') or seg.get('start_text')} 画面")
        block = [f"![图{seg['segment_id']}：{caption}](frames/{seg['image']})", ""]
        if seg.get("screen_text"):
            block.append(f"> 画面文字：{str(seg['screen_text'])[:120]}")
            block.append("")
        return block

    inserted = 0
    leftovers: list[dict] = []
    # 从后往前插，避免行号错位
    plan: list[tuple[int, dict]] = []
    for seg in missing:
        start = seg.get("start") or 0
        image_time = _seconds(seg["image_time"]) if seg.get("image_time") else start
        target = None
        for line_no, lo, hi in headings:
            if lo <= image_time < hi:
                target = line_no
                break
        if target is None:
            leftovers.append(seg)
            continue
        plan.append((target, seg))

    for line_no, seg in sorted(plan, key=lambda item: (item[0], item[1].get("image_time", "")), reverse=True):
        pos = line_no + 1
        while pos < len(lines) and not lines[pos].strip():
            pos += 1
        lines[pos:pos] = figure_block(seg)
        inserted += 1

    new_text = "\n".join(lines)
    if timed_only:
        return new_text, inserted, 0

    # 正文小节都不带时间戳时，图无处安放：按顺序塞进各小节末尾，
    # 而不是统一堆一个「附：分页图示」——附录里只有图、没有内容，读起来像报错。
    if leftovers:
        body = new_text.split("\n")
        sections = section_lines(body)
        if sections:
            ends: list[int] = []
            for pos, start in enumerate(sections):
                end = sections[pos + 1] if pos + 1 < len(sections) else len(body)
                ends.append(end)
            batches: dict[int, list[str]] = {}
            for index, seg in enumerate(leftovers):
                target_end = ends[min(index, len(ends) - 1)]
                batches.setdefault(target_end, []).extend(figure_block(seg))
            for target_end in sorted(batches, reverse=True):
                block = batches[target_end]
                pos = target_end
                while pos > 0 and not body[pos - 1].strip():
                    pos -= 1
                body[pos:pos] = [""] + block
                inserted += 1
            new_text = "\n".join(body)
            leftovers = []
        else:
            # 整篇没有二级小节：只能在文末收一张图
            new_text = new_text.rstrip() + "\n\n![视频截图](frames/{})\n".format(
                leftovers[0]["image"])
            inserted += 1
            leftovers = leftovers[1:]
    new_text = re.sub(r"\n{3,}", "\n\n", new_text)
    return new_text, inserted, len(leftovers)


def drop_missing_images(text: str, target: Path, root: Path | None = None) -> tuple[str, list[str]]:
    """删掉指向不存在文件的图片引用，返回 (新文本, 被删的路径)。

    ``target`` 可以是 markdown 文件本身，也可以是它所在目录。
    图片路径按「markdown 所在目录 → 工作区根目录」两个基准依次尝试，
    这样 ``frames/x.jpg``（旧模板）与 ``../frames/x.jpg``（讲解文档）都能解析。
    """
    removed: list[str] = []
    target = Path(target)
    base = target if target.is_dir() else target.parent
    root = Path(root).resolve() if root else base.parent.resolve()
    bases = [base, root]
    root = root.resolve()

    def repl(match: re.Match) -> str:
        alt, rel = match.group(1), match.group(2)
        rel_clean = rel.split("?")[0].strip()
        if rel_clean.startswith(("http://", "https://", "data:")):
            return match.group(0)
        for candidate_base in bases:
            if (candidate_base / rel_clean).exists():
                return match.group(0)
        removed.append(rel_clean)
        return ""

    new_text = re.sub(r"!\[([^\]]*)\]\(([^)]+)\)", repl, text)
    if removed:
        new_text = re.sub(r"\n{3,}", "\n\n", new_text)
    return new_text, removed


# ---------------------------------------------------------------- 分页生成

PAGE_SYSTEM = ("你是严谨的教材编辑，只依据给定的一页素材写解说；"
               "不编造素材里没有的公式、数字和结论。")

PAGE_PROMPT = """这是教学视频的第 {page} 页（{start} - {end}）。

【画面文字】（从这一页截图上 OCR 出来的原文，可能有识别错误）
{screen}

【这一页老师讲的话】
{speech}

请写一段 2~5 句的书面语解说：
1. 第一句说清这一页在讲什么；
2. 接着讲关键点、结论、公式或步骤，数字与符号以画面文字为准；
3. 只写正文，不要标题、不要插图、不要"以下是"这类开场白；
4. 素材没讲的不要补充；画面文字明显识别错时可以按上下文纠正，拿不准就写"需要人工检查"。
"""

OVERVIEW_SYSTEM = "你是教材编辑，只依据给定的大纲信息写字，不编造。"

OVERVIEW_PROMPT = """下面是一段教学视频的分页大纲。

【课程信息】
{info}

【各页概要】
{outline}

请按下面的小节标题写内容（标题一字不改，直接输出 Markdown，不要输出别的小节）：
{headings}

要求：
1. 每个小节 3~8 行，用 Markdown 列表或短段落；
2. 学习目标写成"你将能够…"；练习要能自检；总结要能当复习提纲；
3. 只依据上面的大纲，不要编造具体数据；
4. 不要重复"分段详细讲解"里的内容。
"""

BODY_HINTS = ("分段", "详细讲解", "推导过程", "操作步骤", "正文")


def _clean_paragraph(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"(?is)<think>.*?</think>", "", text)
    text = re.sub(r"(?m)^\s*/?think\s*$", "", text)
    text = re.sub(r"^```(?:markdown|md)?\s*\n", "", text)
    text = re.sub(r"\n```\s*$", "", text)
    text = re.sub(r"(?m)^#{1,6}\s+.*$", "", text)      # 模型爱自己加标题
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)   # 也不接受它插图
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln and not re.match(r"^(好的|以下是|下面是|这是)", ln)]
    return " ".join(lines).strip()


def _page_prompt(seg: dict) -> list[dict]:
    return [
        {"role": "system", "content": PAGE_SYSTEM},
        {"role": "user", "content": PAGE_PROMPT.format(
            page=seg.get("segment_id"),
            start=seg.get("start_text", ""),
            end=seg.get("end_text", ""),
            screen=(seg.get("screen_text") or "（这一页没有识别到文字）")[:800],
            speech=(seg.get("text") or "（这一页没有讲解）")[:1200],
        )},
    ]


def write_pages(index: dict, llm: LLMClient, *, workers: int = 2,
                page_tokens: int = 420, temperature: float = 0.25,
                thinking_off: bool = False,
                report: ReportFn | None = None, cancelled=None,
                errors: list[str] | None = None) -> tuple[dict[int, str], int]:
    """逐页让模型写解说（并发）。返回 (页号→解说, 失败页数)。

    ``errors``：可选的收集器。逐页失败本来就被吞掉（一页挂不该拖垮整篇），
    但「全页都挂」时上层要能说出**到底为什么**（401 / 404 model not found /
    连接被拒 / 超时），否则界面上只剩一句「模型没有返回任何内容」，等于没线索。
    """
    segments = index.get("segments") or []
    results: dict[int, str] = {}
    if not segments:
        return results, 0

    done = {"n": 0}
    failed = {"n": 0}
    lock = threading.Lock()

    def task(seg: dict) -> tuple[int, str]:
        if cancelled and cancelled():
            raise Cancelled()
        text = ""
        try:
            messages = _page_prompt(seg)
            if thinking_off:
                # qwen3 一类模型会先输出思考块，把输出预算吃光，句子被腰斩
                messages[0]["content"] += "\n/no_think"
            raw = llm.chat(messages, max_tokens=page_tokens,
                           temperature=temperature, cancelled=cancelled)
            text = _clean_paragraph(raw)
            if not text:
                # 偶发空回复（限流/排队），再给一次机会
                raw = llm.chat(messages, max_tokens=page_tokens, temperature=0.1,
                               cancelled=cancelled)
                text = _clean_paragraph(raw)
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - 单页失败不影响整体
            text = ""
            if errors is not None:
                with lock:
                    if not errors:       # 只留第一条，够定位就够了
                        errors.append(f"{type(exc).__name__}: {exc}"[:300])
        with lock:
            done["n"] += 1
            if not text:
                failed["n"] += 1
            if report:
                report("report", 0.40 + 0.42 * done["n"] / len(segments),
                       f"逐页写解说 {done['n']}/{len(segments)}")
        return int(seg["segment_id"]), text

    with ThreadPoolExecutor(max_workers=max(1, min(4, workers))) as pool:
        for seg_id, text in pool.map(task, segments):
            if text:
                results[seg_id] = text
    return results, failed["n"]


def _fallback_note(seg: dict) -> str:
    """模型没写出这一页时的兜底：用字幕原句，标明是原文。"""
    speech = re.sub(r"\s+", " ", str(seg.get("text") or "")).strip()
    if not speech:
        return "（这一页模型没有产出内容，素材里也没有讲解，需要人工补看）"
    return f"（模型未产出，以下是这一页原话整理）{speech[:220]}"


def _bullets_from_pages(segments: list[dict], notes: dict[int, str],
                        limit: int = 24) -> list[str]:
    out: list[str] = []
    for seg in segments:
        line = notes.get(int(seg.get("segment_id")), "")
        first = re.split(r"[。；！？\n]", line)[0].strip() if line else ""
        if not first:
            first = (seg.get("title_hint") or "").strip()
        if first and first not in out:
            out.append(f"- {seg.get('start_text')} ｜ {first[:80]}")
        if len(out) >= limit:
            break
    return out or ["- （素材不足，无法汇总）"]


def _detail_bullets(segments: list[dict], limit: int = 16) -> list[str]:
    """从画面文字里抽「像数字/参数/公式」的片段，作为细节附录。"""
    out: list[str] = []
    for seg in segments:
        screen = (seg.get("screen_text") or "").strip()
        if not screen:
            continue
        chunk = re.sub(r"\s+", " ", screen)[:110]
        out.append(f"- 页{seg['segment_id']}（{seg.get('start_text')}）：{chunk}")
        if len(out) >= limit:
            break
    return out or ["- （这些页没有识别到画面文字）"]


def _alt(text: str, fallback: str = "画面") -> str:
    """图注文本：去掉方括号/尖括号，否则会把 ![alt](src) 语法截断。"""
    clean = re.sub(r"[\[\]<>|]+", " ", str(text or ""))
    clean = re.sub(r"\s+", " ", clean).strip()
    return clean[:60] or fallback


def _page_block(seg: dict, note: str) -> list[str]:
    title = f"### 页 {seg['segment_id']}：{seg.get('start_text')} - {seg.get('end_text')}"
    hint = _alt(seg.get("title_hint") or "", "")
    if hint:
        title += f" ｜ {hint}"
    lines = [title, ""]
    if seg.get("image"):
        caption = _alt(seg.get("title_hint"), f"{seg.get('image_time', seg.get('start_text'))} 画面")
        lines += [f"![图{seg['segment_id']}：{caption}](frames/{seg['image']})", ""]
    if seg.get("screen_text"):
        lines += [f"> 画面文字：{seg['screen_text'][:300]}", ""]
    lines += [note or _fallback_note(seg), ""]
    return lines


def _merge_overview(segments: list[dict], llm: LLMClient | None, index: dict,
                    headings: list[str], *, cancelled=None) -> dict[str, str]:
    """让模型写「分段详细讲解」以外的小节；失败就返回空。"""
    if not llm or not headings:
        return {}
    info = [f"- 标题：{index.get('title', '')}",
            f"- 时长：{index.get('duration_text', '')}",
            f"- 页数：{index.get('segment_count', 0)}"]
    outline = []
    for seg in segments:
        head = (seg.get("title_hint") or "").strip()
        speech = re.sub(r"\s+", " ", str(seg.get("text") or ""))[:70]
        outline.append(f"- 页{seg['segment_id']} {seg.get('start_text')}"
                       f"：{head or speech}")
    messages = [
        {"role": "system", "content": OVERVIEW_SYSTEM},
        {"role": "user", "content": OVERVIEW_PROMPT.format(
            info="\n".join(info), outline="\n".join(outline),
            headings="\n".join(f"## {h}" for h in headings))},
    ]
    try:
        raw = llm.chat(messages, max_tokens=1800, temperature=0.35, cancelled=cancelled)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001
        return {}
    return _split_sections(raw)


def _split_sections(text: str) -> dict[str, str]:
    """把「## 标题 + 内容」切成映射。"""
    out: dict[str, str] = {}
    current = None
    buf: list[str] = []
    for line in (text or "").splitlines():
        if line.startswith("## "):
            if current:
                out[current] = "\n".join(buf).strip()
            current = line[3:].strip()
            buf = []
        elif current:
            buf.append(line)
    if current:
        out[current] = "\n".join(buf).strip()
    return out


def no_output_message(errors: list[str] | None = None) -> str:
    """「一页都没写出来」时给用户看的错误：带上底层原因，别只说一句废话。

    踩过的坑：模型名写错 / Key 过期 / 接口地址连不上，界面只显示
    「模型没有返回任何内容（连接失败或模型不可用）」，用户完全不知道该改哪一项。
    """
    base = "模型没有返回任何内容（连接失败或模型不可用），无法生成讲义"
    detail = next((e for e in (errors or []) if e), "")
    if not detail:
        return base
    low = detail.lower()
    if "404" in detail or "not found" in low or "model_not_found" in low:
        hint = "（模型名可能不存在：去「模型」卡点一次「测试连接」看可用模型）"
    elif "401" in detail or "403" in detail or "unauthor" in low or "invalid api key" in low \
            or "api key" in low or "authentication" in low:
        hint = "（Key 无效或没有该模型的权限）"
    elif "timeout" in low or "timed out" in low or "超时" in detail:
        hint = "（请求超时：把「超时」调大，或换更小/更快的模型）"
    elif ("refused" in low or "connect" in low or "getaddrinfo" in low
          or "ssl" in low or "proxy" in low or "连接" in detail or "拒绝" in detail):
        hint = "（接口地址连不上：检查 base_url、本机网络或代理）"
    elif "429" in detail or "rate limit" in low or "too many requests" in low:
        hint = "（被限流：稍后重试，或把并发调小）"
    else:
        hint = ""
    return f"{base}。底层原因：{detail}{hint}"


def paged_document(index: dict, template: Template, route_result: dict,
                   llm: LLMClient | None, *, workers: int = 2,
                   page_tokens: int = 420, temperature: float = 0.25,
                   thinking_off: bool = False, overview_call: bool = True,
                   report: ReportFn | None = None, cancelled=None) -> tuple[str, list[str]]:
    """分页生成 + 代码装配：每页都有标题、截图、画面文字、解说。

    弱模型一句话写不成整篇教材，但「看懂一页、写两句话」是能做到的。
    结构交给代码保证，内容交给模型，这样才不会退化成只有音频。
    """
    segments = index.get("segments") or []
    if not segments:
        raise PipelineError("没有素材页，无法分页生成")

    warnings: list[str] = []
    notes: dict[int, str] = {}
    failed = 0
    if llm:
        page_errors: list[str] = []
        notes, failed = write_pages(index, llm, workers=workers,
                                    page_tokens=page_tokens, temperature=temperature,
                                    thinking_off=thinking_off,
                                    report=report, cancelled=cancelled,
                                    errors=page_errors)
        if not notes and failed >= len(segments):
            # 一页都没写出来 = 模型不可用；显式要报告时应当报错，而不是静默降级
            raise PipelineError(no_output_message(page_errors))
    missing = len(segments) - len(notes)
    if missing:
        warnings.append(f"有 {missing}/{len(segments)} 页模型没产出解说，已用原话兜底")

    required = [s.lstrip("# ").strip() for s in (template.required_sections or [])]
    if not required:
        required = ["一、课程信息", "二、整体内容概览", "三、分段详细讲解",
                    "四、关键知识点汇总", "五、完整复习提纲"]
    body_name = next((h for h in required if any(k in h for k in BODY_HINTS)), required[min(2, len(required) - 1)])
    others = [h for h in required if h != body_name]

    overview = (_merge_overview(segments, llm, index, others, cancelled=cancelled)
                if overview_call else {})
    if overview_call:
        for name in others:
            if name not in overview:
                warnings.append(f"小节「{name}」模型没写，已用素材兜底")
    else:
        warnings.append("弱模型档位：概览、复习提纲等小节按素材生成，未额外调用模型")

    lines: list[str] = [f"# {index.get('title') or '课程讲义'}", ""]
    lines += [f"> 生成方式：分页生成（{len(notes)}/{len(segments)} 页由模型撰写，其余按素材整理）"
              f"｜ 模板：{template.name}（{template.template_id}）"
              f"｜ 视频类型：{route_result.get('video_type', '')}", ""]

    for name in required:
        if name == body_name:
            lines += [f"## {name}", ""]
            for seg in segments:
                lines += _page_block(seg, notes.get(int(seg["segment_id"]), ""))
            continue

        lines += [f"## {name}", ""]
        if (overview.get(name) or "").strip():
            lines += [overview[name].strip(), ""]
            continue
        # 确定性兜底
        if any(k in name for k in ("课程信息", "说明")):
            lines += [f"- 时长：{index.get('duration_text', '')}",
                      f"- 页数：{len(segments)} ｜ 截图：{index.get('frame_count', 0)} 张",
                      f"- 切分方式：{'按画面翻页' if index.get('segmentation') == 'page' else '按时间窗'}",
                      ""]
        elif any(k in name for k in ("概览", "大纲", "目录")):
            for seg in segments:
                text = seg.get("title_hint") or re.sub(
                    r"\s+", " ", str(seg.get("text") or "")
                )[:40]
                lines.append(
                    f"- 页{seg['segment_id']} {seg.get('start_text')} ｜ {text}"
                )
            lines.append("")
        elif any(k in name for k in ("知识点", "汇总", "要点", "符号")):
            lines += _bullets_from_pages(segments, notes)
            lines.append("")
        elif any(k in name for k in ("细节", "补充", "注意", "易错")):
            lines += _detail_bullets(segments)
            lines.append("")
        elif any(k in name for k in ("复习", "练习", "总结", "作业")):
            lines += [f"{i}. {seg.get('start_text')}："
                      f"{(notes.get(int(seg['segment_id']), '') or _fallback_note(seg))[:90]}"
                      for i, seg in enumerate(segments[:12], start=1)]
            lines.append("")
        else:
            lines += ["（这一节模型没有产出内容，素材里也没有对应信息）", ""]

    return "\n".join(lines).rstrip() + "\n", warnings


def stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _export_label(want_tex: bool, pdf: bool, want_ipynb: bool = False) -> str:
    """写进文档头部的「导出」一项，和实际交付保持一致。"""
    if want_ipynb:
        return "Jupyter Notebook"
    if want_tex:
        return "LaTeX/PDF" if pdf else "LaTeX"
    return "Markdown + LaTeX/PDF" if pdf else "Markdown"
