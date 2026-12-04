# -*- coding: utf-8 -*-
"""报告模板：注册表 + YAML 读取（不依赖 PyYAML）+ 占位符渲染。

模板结构与参考项目 ``video_textbook_agent/prompts/*.yaml`` 保持一致：
    template_id / name / export_type / description
    required_sections   校验时要出现的二级标题
    system_prompt / user_prompt   含 {route_result} {materials_index} 占位符

为什么自己写 YAML 读取：项目坚持零第三方依赖，而模板只需要「标量 + | 块文本 + 列表」
这三种语法，手写一个 60 行的子集解析器比引入 PyYAML 更可控（装了 PyYAML 就优先用它）。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

TEMPLATE_DIR = Path(__file__).resolve().parents[3] / "templates"   # src/videotb/core → 项目根
REGISTRY_FILE = TEMPLATE_DIR / "template_registry.json"

DEFAULT_TEMPLATE = "lecture_document"
# 模板声明的导出类型 → 本项目实际落盘形态
EXPORT_ALIAS = {
    "markdown": "markdown",
    "ipynb": "ipynb",
    "tex": "tex",
    "langchain_project": "project",  # <file path="..."> 文件块 → generated_project/
    "langgraph_project": "project",
}
EXPORT_TYPES = tuple(EXPORT_ALIAS)

# 校验用的「必备章节」：迁移过来的模板里没有这个字段，放在代码里，模板保持原样
REQUIRED_SECTIONS = {
    "lecture_document": ["学习地图", "关键公式与结论速查", "页面对照索引",
                         "自测题与答案要点"],
    "detailed_lecture_notes": ["一、课程信息", "二、整体内容概览", "三、分段详细讲解",
                               "四、关键知识点汇总", "五、重要细节与补充说明",
                               "六、完整复习提纲"],
    "markdown_lesson": ["一、学习目标", "二、预备知识", "三、核心概念",
                        "六、例题讲解", "七、易错点与注意事项", "八、本节总结", "九、课后练习"],
    "math_course_markdown": ["一、学习目标", "二、核心概念", "三、主要公式"],
    "math_derivation_notes": ["一、符号表", "二、问题与目标", "三、推导过程", "四、结果与验证"],
    "politics_course_markdown": ["一、课程概述", "二、核心概念"],
    "general_markdown": [],
    "code_ipynb": [],
    "software_manual_docx": [],
    "math_course_tex": [],
    "math_derivation_tex": [],
    "physics_course_tex": [],
}


@dataclass
class Template:
    template_id: str
    name: str
    export_type: str = "markdown"        # 模板里声明的原值（tex / ipynb / langchain_project…）
    description: str = ""
    system_prompt: str = ""
    user_prompt: str = ""
    required_sections: list[str] = field(default_factory=list)
    file: str = ""

    @property
    def canonical_export(self) -> str:
        """实际落盘形态：markdown / ipynb / tex / project。"""
        return EXPORT_ALIAS.get(self.export_type, "markdown")

    def render(self, route_result: str, materials_index: str,
               validation_report: str = "") -> list[dict]:
        """填充占位符，返回 OpenAI 兼容的 messages。"""
        user = (self.user_prompt
                .replace("{route_result}", route_result)
                .replace("{materials_index}", materials_index)
                .replace("{validation_report}", validation_report))
        return [
            {"role": "system", "content": self.system_prompt or "你是一名严谨的技术教材编辑。"},
            {"role": "user", "content": user},
        ]


# ---------------------------------------------------------------- YAML 子集

def _try_yaml():
    try:
        import yaml  # noqa: PLC0415

        return yaml
    except Exception:  # noqa: BLE001
        return None


def _mini_yaml(text: str) -> dict:
    """只支持标量、``|`` 块文本、``- `` 列表，足够本项目模板用。"""
    data: dict = {}
    lines = text.replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        raw = lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        match = re.match(r"^([A-Za-z_][\w-]*):\s*(.*)$", raw)
        if not match:
            i += 1
            continue
        key, rest = match.group(1), match.group(2).strip()
        if rest in ("|", "|-", ">", ">-"):
            i += 1
            block: list[str] = []
            while i < len(lines) and (not lines[i].strip() or lines[i].startswith((" ", "\t"))):
                block.append(lines[i][2:] if lines[i].startswith("  ") else lines[i].lstrip())
                i += 1
            data[key] = "\n".join(block).rstrip("\n")
            continue
        if rest == "":
            i += 1
            items: list[str] = []
            while i < len(lines) and re.match(r"^\s*-\s+", lines[i]):
                items.append(re.sub(r"^\s*-\s+", "", lines[i]).strip().strip('"\''))
                i += 1
            data[key] = items if items else ""
            continue
        data[key] = rest.strip('"\'')
        i += 1
    return data


def load_yaml(path: Path) -> dict:
    text = Path(path).read_text(encoding="utf-8")
    yaml = _try_yaml()
    if yaml is not None:
        try:
            return yaml.safe_load(text) or {}
        except Exception:  # noqa: BLE001 - 模板语法坏了就退回子集解析
            pass
    return _mini_yaml(text)


# ---------------------------------------------------------------- 注册表


def registry() -> dict:
    if not REGISTRY_FILE.exists():
        return {}
    try:
        return json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def list_templates() -> list[dict]:
    """给界面/接口用的模板清单。"""
    out = []
    for tid, meta in registry().items():
        path = TEMPLATE_DIR / meta.get("file", f"{tid}.yaml")
        name, desc = meta.get("description", ""), meta.get("description", "")
        if path.exists():
            data = load_yaml(path)
            name = data.get("name") or name
            desc = data.get("description") or desc
        out.append({
            "id": tid,
            "name": name,
            "description": desc,
            "export_type": meta.get("export_type", "markdown"),
            "video_types": meta.get("video_types", []),
            "file": meta.get("file", ""),
        })
    return out


def load_template(template_id: str | None) -> Template:
    reg = registry()
    tid = (template_id or DEFAULT_TEMPLATE).strip()
    if tid not in reg:
        tid = DEFAULT_TEMPLATE if DEFAULT_TEMPLATE in reg else next(iter(reg), DEFAULT_TEMPLATE)
    meta = reg.get(tid, {})
    path = TEMPLATE_DIR / meta.get("file", f"{tid}.yaml")
    data = load_yaml(path) if path.exists() else {}
    required = data.get("required_sections") or REQUIRED_SECTIONS.get(tid, [])
    if isinstance(required, str):
        required = [required]
    return Template(
        template_id=data.get("template_id") or tid,
        name=data.get("name") or meta.get("description", tid),
        export_type=data.get("export_type") or meta.get("export_type", "markdown"),
        description=data.get("description") or meta.get("description", ""),
        system_prompt=str(data.get("system_prompt") or ""),
        user_prompt=str(data.get("user_prompt") or ""),
        required_sections=[str(s) for s in required if str(s).strip()],
        file=path.name,
    )


def repair_template() -> Template | None:
    """迁移过来的 repair.yaml：修生成结果用。"""
    path = TEMPLATE_DIR / "repair.yaml"
    if not path.exists():
        return None
    data = load_yaml(path)
    if not data.get("user_prompt"):
        return None
    return Template(
        template_id="repair",
        name=str(data.get("name") or "生成结果修复"),
        export_type="repair",
        system_prompt=str(data.get("system_prompt") or ""),
        user_prompt=str(data.get("user_prompt") or ""),
        file=path.name,
    )


def template_for_video_type(video_type: str) -> str:
    """按视频类型挑模板（路由结果没给 template_id 时兜底）。"""
    for tid, meta in registry().items():
        if video_type in (meta.get("video_types") or []):
            return tid
    return DEFAULT_TEMPLATE
