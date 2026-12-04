# -*- coding: utf-8 -*-
"""校验：对 ``target_output`` 里的产物做结构检查，写 ``validation_report.json``。

报告格式与参考项目一致::

    {"passed": true, "target": "...", "errors": [], "warnings": []}

思路：**error 是硬伤**（文件没有、章节缺、图片引用断了、还是模板占位符），
**warning 是质量问题**（没写时间戳、图用得少、素材被截断）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from .templates import Template

TIME_RE = re.compile(r"\b\d{2}:\d{2}:\d{2}\b")
IMG_RE = re.compile(r"!\[[^\]]*\]\(([^)]+)\)")


def validate_output(target_path: Path, template: Template, index: dict,
                    *, warnings: list[str] | None = None,
                    need_images: bool = True,
                    skip_sections: list[str] | None = None) -> dict:
    """``skip_sections``：明知素材写不出、已被上层主动跳过的小节，不算硬伤。"""
    target_path = Path(target_path)
    warnings = list(warnings or [])
    errors: list[str] = []

    if not target_path.exists():
        return {"passed": False, "target": str(target_path),
                "errors": [f"产物不存在：{target_path}"], "warnings": warnings}

    suffix = target_path.suffix.lower()
    if suffix == ".ipynb":
        # 讲解类模板导出的 notebook 全是 markdown 单元，不该因为没有代码单元判死
        errors.extend(_validate_notebook(
            target_path, warnings,
            need_code=template.canonical_export == "ipynb"))
    elif suffix == ".tex":
        errors.extend(_validate_tex(target_path, warnings))
    else:
        errors.extend(_validate_markdown(target_path, template, index, warnings,
                                         need_images=need_images,
                                         skip_sections=skip_sections or []))

    return {"passed": not errors, "target": str(target_path),
            "errors": errors, "warnings": warnings}


# ---------------------------------------------------------------- Markdown


def _validate_markdown(path: Path, template: Template, index: dict,
                       warnings: list[str], *, need_images: bool = True,
                       skip_sections: list[str] | None = None) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    root = path.parent.parent            # target_output/.. = 工作区根
    errors = []
    skip = {s.lstrip("# ").strip() for s in (skip_sections or [])}

    if len(text.strip()) < 400:
        errors.append(f"正文过短（{len(text.strip())} 字），多半是生成被截断")

    for left in ("{materials_index}", "{route_result}", "TODO:", "<!-- cell -->"):
        if left in text:
            errors.append(f"正文里残留模板占位符或标记：{left}")

    for section in template.required_sections:
        name = section.lstrip("# ").strip()
        if not name or name in skip:
            continue
        if section.startswith("#"):
            if not re.search(rf"^{re.escape(section)}\s", text, re.M) and section not in text:
                errors.append(f"缺少要求的标题：{section}")
        elif name not in text:
            errors.append(f"缺少要求的章节：{name}")

    # 图片引用必须真实存在（先按 markdown 所在目录解析，再退回工作区根目录：
    # 讲解文档里写的是 ../frames/…，旧模板写的是 frames/…，两种都要认）
    root_resolved = root.resolve()
    for rel in IMG_RE.findall(text):
        rel = rel.split("?")[0].strip()
        if rel.startswith(("http://", "https://", "data:")):
            continue
        candidates = [(path.parent / rel).resolve(), (root / rel).resolve()]
        inside = [c for c in candidates
                  if c == root_resolved or root_resolved in c.parents]
        if not inside:
            errors.append(f"图片路径越界：{rel}")
        elif not any(c.exists() for c in inside):
            errors.append(f"图片不存在：{rel}")

    # ── 质量提示 ──
    segments = index.get("segments", []) or []
    stamps = set(TIME_RE.findall(text))
    if segments and len(stamps) < max(2, len(segments) // 4):
        warnings.append(f"时间戳偏少（正文出现 {len(stamps)} 个），可能没有按片段覆盖")

    used_images = len(IMG_RE.findall(text))
    if need_images and index.get("frame_count", 0) > 0:
        segments = index.get("segments") or []
        with_image = sum(1 for seg in segments if seg.get("image"))
        pages = max(1, with_image or int(index.get("segment_count") or len(segments) or 1))
        # 硬伤只有一种：整篇一张图都没有（讲义退化成纯音频）
        if used_images == 0:
            errors.append(f"正文没有引用任何截图（素材有 {pages} 页带图）")
        elif used_images < max(1, pages // 2):
            warnings.append(f"只引用了 {used_images}/{pages} 页的截图，正文偏「纯文字」")
        elif used_images < pages:
            warnings.append(f"引用了 {used_images}/{pages} 页的截图，还有页面没配图")

    if "视频未展开" in text and text.count("视频未展开") > 5:
        warnings.append("「视频未展开」出现过多，说明素材覆盖不足或被截断")

    if "需要人工检查" in text:
        warnings.append("正文中保留了「需要人工检查」标记，建议人工过一遍")
    return errors


# ---------------------------------------------------------------- Notebook


def _validate_notebook(path: Path, warnings: list[str],
                       *, need_code: bool = True) -> list[str]:
    errors: list[str] = []
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return [f"notebook 不是合法 JSON：{exc}"]

    cells = data.get("cells") or []
    if not cells:
        errors.append("notebook 里没有单元")
    if len(cells) < 3:
        warnings.append(f"notebook 只有 {len(cells)} 个单元，内容可能偏少")
    if need_code and not any(c.get("cell_type") == "code" for c in cells):
        errors.append("notebook 里没有代码单元")

    for i, cell in enumerate(cells, start=1):
        source = cell.get("source")
        if isinstance(source, list):
            source = "".join(source)
        if not str(source or "").strip():
            warnings.append(f"第 {i} 个单元是空的")

    code_text = "".join(
        "".join(c.get("source") or []) for c in cells if c.get("cell_type") == "code")
    if code_text:
        try:
            compile(code_text, "<notebook>", "exec")
        except SyntaxError as exc:
            warnings.append(f"代码单元整体无法通过编译检查：{exc.msg}（行 {exc.lineno}）")
    return errors


# ---------------------------------------------------------------- LaTeX


def _validate_tex(path: Path, warnings: list[str]) -> list[str]:
    text = path.read_text(encoding="utf-8", errors="replace")
    errors: list[str] = []
    for item in ("\\documentclass", "\\begin{document}", "\\end{document}"):
        if item not in text:
            errors.append(f"缺少必要 LaTeX 结构：{item}")
    if "\\begin{document}" in text and "\\end{document}" in text:
        if text.find("\\begin{document}") > text.find("\\end{document}"):
            errors.append("\\begin{document} 出现在 \\end{document} 之后")
    for pkg, tip in (("ctex", "建议使用 ctexart 以支持中文"),
                     ("amsmath", "建议引入 amsmath"),
                     ("amssymb", "建议引入 amssymb")):
        if pkg not in text:
            warnings.append(tip)
    if "\\section" not in text:
        warnings.append("未发现 \\section，结构可能不清晰")
    return errors


def save_report(report: dict, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
