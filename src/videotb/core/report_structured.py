# -*- coding: utf-8 -*-
"""【旧引擎 · 结构化拼装】把粗稿 + 截图交给大模型分段消化，再按模板确定性拼装。

为什么要「分段 + 结构化 + 确定性渲染」三段式：

1. 直接让模型写整篇 Markdown，格式每次都不一样，长视频还会被截断；
2. 所以先把素材切成若干段（每段 ``chunk_sec`` 秒），每段只要求返回**固定字段的 JSON**；
3. 最后用渲染器按模板顺序拼装——章节顺序、表格列、清单写不写，全由代码决定，
   模型只能填内容，改不了骨架。这样输出才是「固定格式」。

没配 API 或调用全失败时走本地降级：同样的骨架，用字幕切段填充，并在文末标注。
"""

from __future__ import annotations

import json
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import Cancelled, PipelineError, ReportFn
from .frames import hhmmss, frame_seconds
from .llm import LLMClient, LLMError
from .ocr import ocr_frames
from .rough import is_suspicious, parse_srt
from .vision import image_part, pick_key_frames
from .workspace import Workspace

MEDIA_MODES = ("off", "ocr", "vision")
MEDIA_LABELS = {
    "off": "只用文本（模型看不到画面）",
    "ocr": "OCR 画面文字（本地免费，推荐）",
    "vision": "多模态看图（需要视觉模型）",
}

# ============================================================ 模板（固定格式定义）


@dataclass(frozen=True)
class ReportTemplate:
    id: str
    name: str
    desc: str
    tone: str
    sections: tuple[str, ...]
    chapter_fields: tuple[str, ...]


TEMPLATES: dict[str, ReportTemplate] = {
    "course": ReportTemplate(
        id="course",
        name="图文教程",
        desc="面向自学者：结论先行、概念、分节讲解、操作清单、易错点、自测题",
        tone="面向自学者的中文技术教程，讲清「为什么」再讲「怎么做」",
        sections=("meta", "summary", "objectives", "concepts", "chapters",
                  "checklist", "pitfalls", "glossary", "quiz", "next", "appendix"),
        chapter_fields=("one_liner", "points", "body", "figures", "steps", "pitfalls", "terms"),
    ),
    "lecture": ReportTemplate(
        id="lecture",
        name="课堂讲义",
        desc="面向复习：要点速记、概念对照、分节讲解、术语表，不要练习题",
        tone="课堂讲义，密度高、句子短，方便复习时快速扫读",
        sections=("meta", "summary", "objectives", "concepts", "chapters", "glossary", "next", "appendix"),
        chapter_fields=("one_liner", "points", "body", "figures", "terms"),
    ),
    "lab": ReportTemplate(
        id="lab",
        name="实操手册",
        desc="面向动手：环境要求、步骤卡、命令、验收标准、常见报错",
        tone="动手实操手册，一步一步能照着做，命令和参数必须完整",
        sections=("meta", "summary", "objectives", "chapters", "checklist", "pitfalls", "glossary", "appendix"),
        chapter_fields=("one_liner", "body", "steps", "figures", "pitfalls"),
    ),
}

DEFAULT_TEMPLATE = "course"


def get_template(template_id: str | None) -> ReportTemplate:
    return TEMPLATES.get((template_id or DEFAULT_TEMPLATE).strip(), TEMPLATES[DEFAULT_TEMPLATE])


def templates_info() -> list[dict]:
    return [
        {"id": t.id, "name": t.name, "desc": t.desc, "sections": list(t.sections)}
        for t in TEMPLATES.values()
    ]


# ============================================================ 数据结构


@dataclass
class Chunk:
    index: int
    t_start: float
    t_end: float
    segments: list[dict] = field(default_factory=list)
    frames: list[dict] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{hhmmss(self.t_start)} – {hhmmss(self.t_end)}"

    def transcript(self, limit: int = 6000) -> str:
        lines = [f"[{hhmmss(s['start'])}] {s['text']}" for s in self.segments]
        text = "\n".join(lines)
        return text[:limit]


@dataclass
class Chapter:
    index: int
    title: str
    t_start: float
    t_end: float
    one_liner: str = ""
    points: list[str] = field(default_factory=list)
    body: list[dict] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    pitfalls: list[str] = field(default_factory=list)
    terms: list[dict] = field(default_factory=list)
    figures: list[dict] = field(default_factory=list)
    quiz: list[dict] = field(default_factory=list)
    error: str = ""

    def to_dict(self) -> dict:
        data = asdict(self)
        data["t_start_text"] = hhmmss(self.t_start)
        data["t_end_text"] = hhmmss(self.t_end)
        return data


@dataclass
class MediaContext:
    """画面通道：这一轮报告能「看到」多少画面信息。"""

    mode: str = "off"                        # off | ocr | vision
    ocr: dict[str, str] = field(default_factory=dict)   # 截图名 -> 画面文字
    engine: str = ""
    note: str = ""
    candidates: dict[int, list[dict]] = field(default_factory=dict)  # 段号 -> 候选截图

    def text_of(self, name: str) -> str:
        return (self.ocr.get(name) or "").strip()

    def summary(self) -> str:
        if self.mode == "off":
            return "关闭（模型只能按时间挑图，图注由时间戳生成）"
        if self.mode == "ocr":
            filled = sum(1 for v in self.ocr.values() if v)
            return f"OCR 画面文字（{self.engine or '未知后端'}，{filled}/{len(self.ocr)} 帧有文字）"
        filled = sum(1 for v in self.ocr.values() if v)
        return f"多模态看图 + OCR（{filled}/{len(self.ocr)} 帧有文字）"


@dataclass
class ReportData:
    template: str
    title: str
    source: dict
    summary: list[str] = field(default_factory=list)
    objectives: list[str] = field(default_factory=list)
    concepts: list[dict] = field(default_factory=list)
    chapters: list[Chapter] = field(default_factory=list)
    checklist: list[str] = field(default_factory=list)
    pitfalls: list[str] = field(default_factory=list)
    glossary: list[dict] = field(default_factory=list)
    quiz: list[dict] = field(default_factory=list)
    next_steps: list[str] = field(default_factory=list)
    generated_by: str = "llm"
    usage: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "template": self.template,
            "title": self.title,
            "source": self.source,
            "summary": self.summary,
            "objectives": self.objectives,
            "concepts": self.concepts,
            "chapters": [c.to_dict() for c in self.chapters],
            "checklist": self.checklist,
            "pitfalls": self.pitfalls,
            "glossary": self.glossary,
            "quiz": self.quiz,
            "next_steps": self.next_steps,
            "generated_by": self.generated_by,
            "usage": self.usage,
            "warnings": self.warnings,
        }


# ============================================================ 分段


def plan_chunks(
    segments: list[dict],
    frames: list[dict],
    *,
    chunk_sec: int = 240,
    max_chunks: int = 10,
) -> list[Chunk]:
    """按时间把字幕和截图切成若干段，段数不超过 max_chunks。"""
    clean = [s for s in segments if not is_suspicious(s["text"])]
    if not clean:
        raise PipelineError("没有可用字幕，无法生成报告（先跑转写）")

    total = max(s["end"] for s in clean)
    chunk_sec = max(30, int(chunk_sec or 240))
    max_chunks = max(1, int(max_chunks or 10))

    count = max(1, min(max_chunks, int(total // chunk_sec) + (1 if total % chunk_sec else 0)))
    span = max(chunk_sec, total / count)
    chunks: list[Chunk] = []
    for i in range(int(total // span) + (1 if total % span else 0)):
        lo, hi = i * span, min((i + 1) * span, total + 0.001)
        seg_in = [s for s in clean if lo <= s["start"] < hi]
        frame_in = [f for f in frames if lo <= f["sec"] < hi]
        if not seg_in and not frame_in:
            continue
        chunks.append(Chunk(len(chunks) + 1, lo, hi, seg_in, frame_in))
    if not chunks:
        raise PipelineError("分段结果为空")
    return chunks


# ============================================================ 提示词

SYSTEM_PROMPT = """你是一名严谨的技术教材编辑。你的素材来自一段技术视频：
机器转写的逐字稿（可能有错别字、专有名词识别错误）+ 若干截图文件名（时间戳在文件名里）。
你的任务是把这一小段素材整理成教材的一节，并且只输出 JSON。

硬性规则：
1. 只写素材里有的内容。素材没讲的，写「视频未展开」，不要补充你自己的知识去填空。
2. 逐字稿是机器识别的，专有名词请结合上下文推断正确写法；无法确定的保留原文并标注「疑似」。
3. 保留时间戳线索（形如 03:15），方便读者回看原视频。
4. 术语第一次出现时给出英文原文（放在 en 字段）。
5. 不要输出 Markdown 语法，只输出 JSON 对象；不要解释你做了什么。
6. JSON 字段说明里的字数和格式要求只是**给你的写作约束**，绝不是让你照抄的正文。
   例如看到「每段 20~40 字」，你要写出真正 20~40 字的要点，而不是输出「每段 20~40 字」这句话。
7. 下面会给一个格式示例。示例讲的是另一个主题，只为示范字段怎么填；
   示例里的技术名词、命令、数字、结论**一律不得**出现在你的输出里。"""

CHUNK_SCHEMA = """{
  "chapter_title": "这一节的标题",
  "one_liner": "这一节的一句话结论",
  "points": ["要点1", "要点2"],
  "concepts": [{"term": "中文术语", "en": "英文原文，无则空串", "explain": "解释这个术语在视频里的意思"}],
  "body": [{"h": "小节标题", "p": "这一小节的讲解段落"}],
  "steps": ["照着能做的步骤或命令"],
  "pitfalls": ["容易出错的地方"],
  "figures": [{"frame": "截图文件名", "caption": "这张图在说明什么"}],
  "quiz": [{"q": "自测问题", "a": "参考答案"}]
}"""

CHUNK_EXAMPLE = """{"chapter_title": "用 LoRA 降低显存占用",
 "one_liner": "冻结主干只训练低秩旁路，单卡 24G 也能微调 7B 模型",
 "points": ["LoRA 把增量权重分解成两个小矩阵，参数量下降两个数量级", "秩 r 越大越接近全参微调，但显存和耗时同步上升"],
 "concepts": [{"term": "低秩分解", "en": "low-rank decomposition", "explain": "把大矩阵近似成两个瘦长矩阵相乘，减少可训练参数"}],
 "body": [{"h": "为什么显存会爆", "p": "全参微调要为每个参数存梯度与优化器状态，7B 模型约需 60G 以上显存。"}],
 "steps": ["pip install peft", "把 LoraConfig 的 r 设成 8 后包住模型"],
 "pitfalls": ["r 设太大反而比全参微调更慢", "学习率通常要比全参微调大一个数量级"],
 "figures": [{"frame": "frame_0007_000090s.jpg", "caption": "LoRA 的旁路结构"}],
 "quiz": [{"q": "秩 r 变大对显存有什么影响？", "a": "可训练参数变多，优化器状态随之变大，显存占用上升"}]}"""

SUMMARY_SCHEMA = """{
  "summary": ["整篇的一句话总结"],
  "objectives": ["学完之后能做到的具体事情"],
  "concepts": [{"term": "中文术语", "en": "英文原文", "explain": "解释"}],
  "glossary": [{"term": "中文术语", "en": "英文原文", "def": "一句话定义"}],
  "next": ["可以继续深入的方向"]
}"""

# 小模型爱把字段说明当正文抄回来，这里做统一清洗
_ECHO_PATTERNS = (
    "本段要点", "每段 20~40 字", "讲解 2~4 句", "易错点/踩坑提醒", "可执行的操作步骤或命令",
    "图注 15 字以内", "截图文件名", "这张图在说明什么", "这一节的标题", "这一节的一句话结论",
    "学完能做到的事", "一句话总结", "整篇的一句话总结", "解释这个术语", "中文术语",
    "英文原文", "照着能做的步骤或命令", "容易出错的地方", "这一小节的讲解段落", "小节标题",
    "自测问题", "参考答案", "结合上下文推断", "视频未展开", "字段说明", "示例（内容是假想主题",
)
# 短词必须精确匹配才算回抄，避免把正常正文里的「术语」二字误杀
_ECHO_EXACT = {
    "中文术语", "英文原文", "解释", "术语", "要点", "要点1", "要点2", "要点3",
    "小节标题", "讲解", "参考答案", "自测问题", "知识点", "内容", "无", "空",
    "本段要点 2~5 条", "一句话结论", "这一节的标题", "解答", "答案",
}


def _is_echo(text: str) -> bool:
    """判断这段文字是不是把 prompt 里的字段说明抄了下来。"""
    if not text:
        return True
    stripped = text.strip(" 　\"'「」:：")
    if stripped in _ECHO_EXACT:
        return True
    if len(text) < 6:
        return False
    hits = sum(1 for pat in _ECHO_PATTERNS if pat in text)
    return hits >= 1 and len(text) <= 60


def _figure_block(chunk: Chunk, media: MediaContext) -> str:
    """这一段可用截图 + 它们画面上的文字（OCR）。"""
    items = media.candidates.get(chunk.index) or [{"name": f["name"], "sec": f["sec"]} for f in chunk.frames]
    if not items:
        return "（这一段没有截图）"
    lines = []
    for item in items[:6]:
        text = media.text_of(item["name"])
        if text:
            lines.append(f"- {item['name']} ｜ 画面文字：{text[:220]}")
        else:
            lines.append(f"- {item['name']} ｜ 画面文字：无法识别（可能是纯图形/照片）")
    return "\n".join(lines)


def _chunk_prompt(chunk: Chunk, template: ReportTemplate, meta: dict,
                  media: MediaContext | None = None) -> list[dict]:
    media = media or MediaContext()
    figures = _figure_block(chunk, media)

    if media.mode == "vision":
        vision_note = ("注意：本次同时提供上面这几张截图的图像，顺序与列表一致；"
                       "写图注时以你看到的内容为准，但公式与数字必须能在画面文字里找到依据。")
    elif media.mode == "ocr":
        vision_note = ("注意：你看到的是系统从画面里识别出的文字（可能有识别误差）。"
                       "图注只能基于这些文字写，不要描述文字里没有的东西。")
    else:
        vision_note = ("注意：你看不到画面，只有截图文件名。"
                       "因此 figures 请返回空数组，配图会由程序按时间戳自动生成。")

    user = f"""视频标题：{meta.get('title', '')}
本段覆盖时间：{chunk.label}
写作口吻：{template.tone}

本段可用截图（只能从这里选，用来配图）：
{figures}

本段逐字稿（带时间戳，机器转写）：
```
{chunk.transcript()}
```

{vision_note}

请按下面的字段输出 JSON（字段一个都不能少，没有内容用空数组）：
{CHUNK_SCHEMA}

下面是一个**格式示例**，讲的是完全不同的主题，只示范字段怎么填；里面的技术名词、命令、数字一律不得出现在你的输出里：
{CHUNK_EXAMPLE}"""

    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]
    if media.mode == "vision":
        parts: list[dict] = [{"type": "text", "text": user}]
        for item in (media.candidates.get(chunk.index) or [])[:4]:
            image = Path(meta.get("frames_dir", "")) / item["name"]
            try:
                parts.append({"type": "text", "text": f"图：{item['name']}"})
                parts.append(image_part(image))
            except Exception:  # noqa: BLE001 - 单张图读不了不影响整段
                continue
        messages.append({"role": "user", "content": parts})
    else:
        messages.append({"role": "user", "content": user})
    return messages


def _summary_prompt(chapters: list[Chapter], template: ReportTemplate, meta: dict) -> list[dict]:
    digest = "\n".join(
        f"{i + 1}. {c.title}（{hhmmss(c.t_start)}）：{c.one_liner}｜要点：{'；'.join(c.points[:3])}"
        for i, c in enumerate(chapters)
    )
    user = f"""视频标题：{meta.get('title', '')}
时间范围：0:00 – {hhmmss(chapters[-1].t_end if chapters else 0)}
写作口吻：{template.tone}

下面是已经把逐字稿整理成的 {len(chapters)} 节：
{digest}

请基于这些节输出整体性内容，只输出 JSON：
{SUMMARY_SCHEMA}

注意：不要引入上面没出现过的信息；数字、结论必须能在上面找到依据。"""
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": user}]


# ============================================================ JSON 规范化


def _s(value, limit: int = 400) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, list):
        value = "；".join(_s(v) for v in value)
    text = str(value).strip().replace("\n", " ")[:limit]
    return "" if _is_echo(text) else text


def _list(value, limit: int = 12) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [v for v in value.replace("；", "\n").split("\n") if v.strip()] or [value]
    if not isinstance(value, list):
        value = [value]
    out: list[str] = []
    for item in value[:limit]:
        text = _s(item, 300)
        if text and text not in out:
            out.append(text)
    return out


def _dicts(value, keys: tuple[str, ...], limit: int = 20) -> list[dict]:
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return []
    out: list[dict] = []
    for item in value[:limit]:
        if isinstance(item, str):
            item = {keys[0]: item}
        if not isinstance(item, dict):
            continue
        row = {k: _s(item.get(k), 400) for k in keys}
        if any(row.values()):
            out.append(row)
    return out


def _clean_title(text: str, fallback: str) -> str:
    title = (text or "").strip().strip("「」\"'").rstrip("。.…···· ")
    if len(title) > 2 and title not in ("无", "未知"):
        return title[:40]
    return fallback


# 小模型会把示例内容一起抄回来。这里记录示例里的「特有短语」，
# 只有当素材里根本没出现这些词、模型却写了出来，才判定为串味并清掉。
_EXAMPLE_PHRASES = (
    "LoRA", "low-rank decomposition", "低秩旁路", "单卡 24G", "7B 模型", "低秩分解", "LoraConfig", "peft",
    "全参微调", "显存会爆", "梯度与优化器状态", "秩 r", "秩r", "两个瘦长矩阵", "两个小矩阵",
)


def _scrub_example_bleed(chapter: Chapter, source: str) -> Chapter:
    """把明显来自示例、而非素材的内容清空。"""

    def bad(text: str) -> bool:
        return bool(text) and any(p in text and p not in source for p in _EXAMPLE_PHRASES)

    if bad(chapter.one_liner):
        chapter.one_liner = ""
    chapter.points = [p for p in chapter.points if not bad(p)]
    chapter.steps = [s for s in chapter.steps if not bad(s)]
    chapter.pitfalls = [p for p in chapter.pitfalls if not bad(p)]
    chapter.body = [b for b in chapter.body if not (bad(b.get("p", "")) or bad(b.get("h", "")))]
    chapter.terms = [t for t in chapter.terms if not (bad(t.get("term", "")) or bad(t.get("explain", "")))]
    chapter.quiz = [q for q in chapter.quiz if not (bad(q.get("q", "")) or bad(q.get("a", "")))]
    if bad(chapter.title):
        chapter.title = f"第 {chapter.index} 段（{hhmmss(chapter.t_start)}）"

    # 图注串味就丢掉这张图；如果一张都不剩，留开头那一帧当版面锚点
    kept = [f for f in chapter.figures if not bad(f.get("caption", ""))]
    if not kept and chapter.figures:
        kept = [{"frame": chapter.figures[0]["frame"], "caption": ""}]
    chapter.figures = kept
    return chapter


def _dedupe_chapters(chapters: list[Chapter]) -> list[str]:
    """不同分段给出完全相同的结论，通常是模型在复读，留第一条即可。"""
    notes: list[str] = []
    seen: dict[str, int] = {}
    for ch in chapters:
        signature = (ch.one_liner or "") + "|" + "|".join(ch.points[:3])
        if not signature.strip("|"):
            continue
        if signature in seen:
            first = seen[signature]
            notes.append(f"第 {ch.index} 段与第 {first} 段内容重复，已保留第一次出现")
            ch.one_liner = ""
            ch.points = []
            ch.body = []
        else:
            seen[signature] = ch.index
    return notes


def _bleeds_example(text: str, source: str) -> bool:
    return bool(text) and any(p in text and p not in source for p in _EXAMPLE_PHRASES)


def _clean_strings(values: list[str], source: str) -> list[str]:
    return [v for v in values if not _bleeds_example(v, source)]


def _clean_dicts(rows: list[dict], source: str) -> list[dict]:
    return [r for r in rows if not _bleeds_example(" ".join(str(v) for v in r.values()), source)]


def _bigrams(text: str) -> set[str]:
    text = re.sub(r"\s+", "", text or "")
    return {text[i:i + 2] for i in range(len(text) - 1)} if len(text) > 1 else ({text} if text else set())


def _grounded_caption(caption: str, screen_text: str) -> bool:
    """图注能不能在画面文字里找到依据。

    没有 OCR 文本时无从校验，只能放行（多模态模式就是这样）；
    有 OCR 文本时，要求图注与画面文字有足够的字符二元组重合。
    """
    if not caption:
        return False
    if not screen_text:
        return True
    a, b = _bigrams(caption), _bigrams(screen_text)
    if not a:
        return False
    overlap = len(a & b) / len(a)
    return overlap >= 0.25


def _fallback_caption(sec: float, screen_text: str) -> str:
    """确定性图注：时间戳 +（如果有）画面首行文字。绝不编造。"""
    head = ""
    if screen_text:
        first = re.split(r"[。！？\n]", screen_text.strip())[0].strip()
        head = first[:24]
    return f"{hhmmss(sec)} 画面" + (f" · {head}" if head else "")


def _norm_chapter(data: dict, chunk: Chunk, valid_frames: set[str],
                  media: MediaContext | None = None) -> Chapter:
    media = media or MediaContext()
    data = data or {}

    # 候选图：有画面通道时用该段的候选集，否则用这一段全部截图
    candidates = [i["name"] for i in media.candidates.get(chunk.index, [])] or [
        f["name"] for f in chunk.frames]

    figures: list[dict] = []
    if media.mode != "off":
        for fig in _dicts(data.get("figures"), ("frame", "caption")):
            name = Path(fig["frame"]).name
            if not name or name not in candidates or all(f["frame"] != name for f in figures):
                continue
            screen_text = media.text_of(name)
            caption = fig["caption"] or ""
            if _grounded_caption(caption, screen_text):
                figures.append({"frame": name, "caption": caption})
            elif screen_text:
                sec = _frame_sec(chunk, name)
                figures.append({"frame": name, "caption": _fallback_caption(sec, screen_text)})
        if not figures and candidates:
            name = candidates[0]
            figures.append({"frame": name,
                            "caption": _fallback_caption(_frame_sec(chunk, name), media.text_of(name))})
    else:
        # 关闭画面通道：配图由程序按时间决定，图注只写时间和（万一有的）OCR 首行
        for name in candidates[:2]:
            figures.append({"frame": name,
                            "caption": _fallback_caption(_frame_sec(chunk, name), media.text_of(name))})

    return Chapter(
        index=chunk.index,
        title=_clean_title(_s(data.get("chapter_title") or data.get("title"), 60),
                           f"第 {chunk.index} 段（{hhmmss(chunk.t_start)}）"),
        t_start=chunk.t_start,
        t_end=chunk.t_end,
        one_liner=_s(data.get("one_liner"), 160),
        points=_list(data.get("points"), 6),
        body=_dicts(data.get("body"), ("h", "p"), 8),
        steps=_list(data.get("steps"), 8),
        pitfalls=_list(data.get("pitfalls"), 6),
        terms=_dicts(data.get("concepts"), ("term", "en", "explain"), 8),
        figures=figures,
        quiz=_dicts(data.get("quiz"), ("q", "a"), 4),
    )


def _frame_sec(chunk: Chunk, name: str) -> float:
    for item in chunk.frames:
        if item.get("name") == name:
            return float(item.get("sec") or 0.0)
    return float(frame_seconds(name) if frame_seconds(name) >= 0 else chunk.t_start)


# ============================================================ 渲染（固定格式）

_CN_NUM = "一二三四五六七八九十"


def _cn(index: int) -> str:
    return _CN_NUM[index - 1] if 1 <= index <= len(_CN_NUM) else str(index)


def render_report(data: ReportData, template: ReportTemplate) -> str:
    """按模板顺序渲染。章节编号、表格列、清单样式全部由这里决定。"""
    out: list[str] = [f"# {data.title}", ""]
    src = data.source
    out += [
        f"> 生成时间：{src.get('generated_at', '')} ｜ 格式：{template.name}（{template.id}）"
        f" ｜ 生成方式：{'大模型分段整理' if data.generated_by == 'llm' else '本地规则整理（未接入大模型）'}",
        f"> 来源：{src.get('video') or src.get('workspace')}"
        + (f" ｜ 时长 {src.get('duration_text')}" if src.get("duration_text") else "")
        + f" ｜ 截图 {src.get('frames', 0)} 张 ｜ 分段 {len(data.chapters)} 段",
        "",
    ]

    section_no = 0
    titles = {
        "meta": None,
        "summary": "一页摘要",
        "objectives": "学习目标",
        "concepts": "核心概念",
        "chapters": "分节讲解",
        "checklist": "操作清单",
        "pitfalls": "常见坑",
        "glossary": "术语表",
        "quiz": "自测题",
        "next": "回顾与延伸",
        "appendix": None,
    }

    def section(name: str) -> str:
        nonlocal section_no
        section_no += 1
        return f"## {_cn(section_no)}、{titles[name]}"

    for name in template.sections:
        if name == "meta":
            continue

        if name == "summary":
            out += [section("summary"), ""]
            if data.summary:
                out += [f"- {s}" for s in data.summary]
            else:
                out += ["- 本节内容较少，视频未展开。"]
            out.append("")

        elif name == "objectives":
            out += [section("objectives"), ""]
            out += [f"- {s}" for s in (data.objectives or ["（视频未展开）"])]
            out.append("")

        elif name == "concepts":
            out += [section("concepts"), ""]
            rows = data.concepts or [{"term": c["term"], "en": c["en"], "explain": c["explain"]}
                                     for ch in data.chapters for c in ch.terms][:12]
            if rows:
                out += ["| 术语 | 英文 | 说明 |", "|---|---|---|"]
                out += [f"| {r['term']} | {r['en']} | {r['explain']} |".replace("|  |", "| — |") for r in rows]
            else:
                out.append("（视频未展开）")
            out.append("")

        elif name == "chapters":
            out += [section("chapters"), ""]
            for ch in data.chapters:
                out += [f"### {ch.index}. {ch.title}（{hhmmss(ch.t_start)} – {hhmmss(ch.t_end)}）", ""]
                if ch.error:
                    out += [f"> 这一段整理失败：{ch.error}", ""]
                if "one_liner" in template.chapter_fields and ch.one_liner:
                    out += [f"**一句话结论**：{ch.one_liner}", ""]
                if "points" in template.chapter_fields and ch.points:
                    out += [f"- {p}" for p in ch.points]
                    out.append("")
                if "body" in template.chapter_fields and ch.body:
                    for block in ch.body:
                        if block.get("h"):
                            out += [f"#### {block['h']}", ""]
                        if block.get("p"):
                            out += [block["p"], ""]
                if "figures" in template.chapter_fields and ch.figures:
                    for fig in ch.figures:
                        out += [f"![{fig['caption'] or fig['frame']}](frames/{fig['frame']})", ""]
                        if fig["caption"]:
                            out += [f"> {fig['caption']}", ""]
                if "steps" in template.chapter_fields and ch.steps:
                    out += ["**操作步骤**", ""]
                    out += [f"{i}. {s}" for i, s in enumerate(ch.steps, 1)]
                    out.append("")
                if "pitfalls" in template.chapter_fields and ch.pitfalls:
                    out += ["**易错点**", ""]
                    out += [f"- {s}" for s in ch.pitfalls]
                    out.append("")
                if "terms" in template.chapter_fields and ch.terms and "concepts" not in template.sections:
                    out += ["**本节术语**", ""]
                    out += [f"- {t['term']}（{t['en']}）：{t['explain']}" for t in ch.terms]
                    out.append("")

        elif name == "checklist":
            out += [section("checklist"), ""]
            items = data.checklist or [f"{c.title}：{c.one_liner}" for c in data.chapters if c.one_liner]
            out += [f"- [ ] {i}" for i in (items or ["（视频未展开）"])]
            out.append("")

        elif name == "pitfalls":
            out += [section("pitfalls"), ""]
            items = data.pitfalls or [p for c in data.chapters for p in c.pitfalls]
            out += [f"- {i}" for i in (items or ["视频未提到明显易错点。"])]
            out.append("")

        elif name == "glossary":
            out += [section("glossary"), ""]
            rows = data.glossary
            if rows:
                out += ["| 术语 | 英文 | 定义 |", "|---|---|---|"]
                out += [f"| {r['term']} | {r['en']} | {r['def']} |".replace("|  |", "| — |") for r in rows]
            else:
                out.append("（视频未展开）")
            out.append("")

        elif name == "quiz":
            out += [section("quiz"), ""]
            items = data.quiz or [q for c in data.chapters for q in c.quiz]
            if items:
                for i, item in enumerate(items, 1):
                    out += [f"**Q{i}.** {item['q']}", "", f"> 答案：{item['a'] or '（素材未给出）'}", ""]
            else:
                out += ["（视频未展开）", ""]

        elif name == "next":
            out += [section("next"), ""]
            out += [f"- {s}" for s in (data.next_steps or ["回看原视频对应片段，补全素材未展开的部分。"])]
            out.append("")

        elif name == "appendix":
            out += ["## 附录 A：时间戳索引", "", "| 时间 | 章节 | 截图 |", "|---|---|---|"]
            for ch in data.chapters:
                figs = "、".join(f["frame"] for f in ch.figures) or "—"
                out.append(f"| {hhmmss(ch.t_start)} | {ch.title} | {figs} |")
            out += ["", "## 附录 B：生成说明", ""]
            out += [
                f"- 模型：`{src.get('model') or '—'}` ｜ 服务：`{src.get('api_base') or '—'}`",
                f"- 分段：{len(data.chapters)} 段 ｜ 每段约 {src.get('chunk_sec', 0)} 秒视频",
                f"- 画面：{src.get('media') or '关闭'}",
            ]
            if src.get("media_note"):
                out.append(f"- OCR 备注：{src['media_note']}")
            if data.usage:
                u = data.usage
                out.append(f"- 用量：{u.get('calls', 0)} 次调用，输入 {u.get('prompt_tokens', 0)} / "
                           f"输出 {u.get('completion_tokens', 0)} tokens，耗时 {u.get('seconds', 0)}s")
            for warn in data.warnings:
                out.append(f"- ⚠ {warn}")
            out += [
                "- 逐字稿由 Whisper 机器转写，未经人工校对；公式、数字、结论以截图画面文字为准。",
                "- 模板固定，「视频未展开」表示素材里没有对应内容，不是遗漏。",
                "",
            ]

    return "\n".join(out).rstrip() + "\n"


# ============================================================ 本地降级


def build_local_report(
    chunks: list[Chunk],
    *,
    template: ReportTemplate,
    meta: dict,
    media: MediaContext | None = None,
) -> ReportData:
    """没有大模型时，用同一套骨架做规则化整理。"""
    media = media or MediaContext()
    chapters: list[Chapter] = []
    for chunk in chunks:
        text = " ".join(s["text"] for s in chunk.segments).strip()
        sentences = [p.strip() for p in re.split(r"(?<=[。！？.!?])\s*", text) if p.strip()]
        body: list[dict] = []
        buffer: list[str] = []
        for sent in sentences:
            buffer.append(sent)
            if len(" ".join(buffer)) > 120:
                body.append({"h": "", "p": " ".join(buffer)})
                buffer = []
        if buffer:
            body.append({"h": "", "p": " ".join(buffer)})

        steps = [s for s in sentences if re.match(r"^(pip|python|conda|npm|git|\$|>>>|import|from)\b", s.strip())]
        pitfalls = [s for s in sentences if any(k in s for k in ("注意", "不要", "否则", "容易", "坑", "报错"))]

        chapters.append(Chapter(
            index=chunk.index,
            title=f"{hhmmss(chunk.t_start)} 起的内容",
            t_start=chunk.t_start,
            t_end=chunk.t_end,
            one_liner=sentences[0][:80] if sentences else "（本段无有效语音）",
            points=[],
            body=body[:6],
            steps=steps[:6],
            pitfalls=pitfalls[:6],
            figures=[
                {"frame": f["name"],
                 "caption": _fallback_caption(float(f["sec"]), media.text_of(f["name"]))}
                for f in (media.candidates.get(chunk.index) or chunk.frames[:4])[:3]
            ],
        ))

    return ReportData(
        template=template.id,
        title=meta.get("title", ""),
        source=meta,
        summary=[f"{hhmmss(0)} – {hhmmss(chapters[-1].t_end)}：共 {len(chapters)} 段，"
                 f"{meta.get('frames', 0)} 张截图。本地规则整理，未做语义改写。"],
        objectives=["（需要接入大模型才能生成；见「报告与 API」）"],
        concepts=[],
        chapters=chapters,
        checklist=[c.one_liner for c in chapters if c.one_liner][:8],
        pitfalls=[p for c in chapters for p in c.pitfalls][:8],
        glossary=[],
        quiz=[],
        next_steps=["配置大模型 API 后重新生成本报告，可获得概念表、自测题与语义化讲解。"],
        generated_by="local",
        warnings=["未接入大模型：本文件是规则化整理，只做了分段与配图。"],
    )


# ============================================================ 主流程


def _collect_frames(ws: Workspace, frames_dir: Path | None = None) -> list[dict]:
    base = frames_dir or ws.frames_dir
    out = []
    for p in sorted(base.glob("*.jpg"), key=lambda x: frame_seconds(x.name)):
        sec = frame_seconds(p.name)
        if sec >= 0:
            out.append({"sec": sec, "name": p.name})
    return out


def generate_report(
    ws: Workspace,
    *,
    template_id: str = DEFAULT_TEMPLATE,
    chunk_sec: int = 240,
    max_chunks: int = 10,
    workers: int = 2,
    llm: LLMClient | None = None,
    srt_path: Path | None = None,
    title: str = "",
    video: str = "",
    video_url: str = "",
    duration: float = 0.0,
    media_mode: str = "off",
    ocr_engine: str = "auto",
    vision_frames: int = 2,
    ocr_max_chars: int = 600,
    frame_dedupe: bool = True,
    projection: dict | None = None,
    report: ReportFn | None = None,
    cancelled=None,
) -> dict:
    """生成固定格式报告，写入 ``report.md`` 与 ``report.json``。

    ``media_mode`` 决定报告能「看到」多少画面：
      off    只用文本，配图与图注由程序按时间戳生成（零成本、绝不编造）
      ocr    本地 OCR 读画面文字，喂给文本模型（推荐：准、便宜、离线）
      vision 把截图作为图片发给多模态模型（能理解图示，成本最高）
    """
    template = get_template(template_id)
    media_mode = media_mode if media_mode in MEDIA_MODES else "off"
    srt = srt_path or next(iter(ws.srt_files()), None)
    frames = _collect_frames(ws)

    def _pick_title() -> str:
        for candidate in (title, ws.manifest().get("title", ""),
                          re.sub(r"^\d+-\d+\.", "", srt.stem) if srt else "", ws.root.name):
            if candidate and str(candidate).strip():
                return str(candidate).strip()
        return "未命名报告"

    projection = projection or {}
    meta = {
        "title": _pick_title(),
        "video": projection.get("video_path", "") if projection else video or ws.manifest().get("video", ""),
        "video_url": video_url or ws.manifest().get("video_url", ""),
        "workspace": projection.get("workspace", ws.name),
        "frames": len(frames),
        "frames_dir": str(ws.frames_dir),
        "duration_text": projection.get("duration_text") or (hhmmss(duration) if duration else ""),
        "generated_at": projection.get("generated_at") or time.strftime("%Y-%m-%d %H:%M:%S"),
        "chunk_sec": chunk_sec,
        "template": template.id,
        "media_mode": media_mode,
        "model": llm.cfg.model if llm else "",
        "api_base": llm.cfg.base_url if llm else "",
    }

    def say(frac: float, msg: str) -> None:
        if report:
            report("report", max(0.0, min(1.0, frac)), msg)

    if srt is None:
        raise PipelineError("工作区里没有带时间轴的字幕（.srt/.vtt/.json），无法分段（先跑转写）")

    segments = parse_srt(srt)
    chunks = plan_chunks(segments, frames, chunk_sec=chunk_sec, max_chunks=max_chunks)
    say(0.02, f"分段完成：{len(chunks)} 段，共 {len(segments)} 条字幕、{len(frames)} 张截图")

    # ── 画面通道：挑代表帧 + 读画面文字 ─────────────────────
    media = MediaContext(mode=media_mode)
    if media_mode != "off" and chunks:
        per = max(1, int(vision_frames))
        pool: list[dict] = []
        for chunk in chunks:
            paths = [ws.frames_dir / f["name"] for f in chunk.frames]
            if frame_dedupe and len(paths) > per:
                picked = pick_key_frames(paths, limit=max(per, 3))
            else:
                picked = paths[:max(per, 3)]
            items = [{"name": p.name, "sec": float(frame_seconds(p.name))} for p in picked]
            media.candidates[chunk.index] = items
            pool.extend(items)
        say(0.04, f"画面：{len(pool)} 张候选截图（去重后），开始读画面文字…")
        try:
            if ws.publication and ws.publication.ocr:
                from .ocr import display_ocr

                records = ws.publication.ocr
                media.ocr = {item["name"]: display_ocr(records[item["name"]], ocr_max_chars)
                             for item in pool if item["name"] in records}
                used_engine = next((r["ocr_backend"]["name"] for r in records.values()
                                    if r["ocr_status"] in ("ok", "empty")), "")
            else:
                media.ocr, used_engine = ocr_frames(
                    pool, ws.frames_dir, engine=ocr_engine, max_chars=ocr_max_chars,
                    report=lambda _stage, frac, msg: say(0.04 + 0.26 * frac, msg),
                    cancelled=cancelled,
                )
            filled = sum(1 for v in media.ocr.values() if v)
            media.engine = "" if used_engine == "cache" else used_engine
            if used_engine == "cache" or not media.engine:
                media.engine = "缓存" if used_engine == "cache" else (used_engine or "未知后端")
            say(0.30, f"画面文字：{filled}/{len(media.ocr)} 帧可用")
            if media_mode == "vision" and not media.ocr:
                say(0.30, "画面文字为空：多模态模式下将以图像为准")
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001 - OCR 挂了不影响文本流程
            media.note = str(exc)[:160]
            say(0.30, f"OCR 不可用，退回时间戳图注：{media.note}")

    data: ReportData
    if llm is None:
        data = build_local_report(chunks, template=template, meta=meta, media=media)
        say(0.8, "本地规则整理完成（未调用大模型）")
    else:
        valid_frames = {f["name"] for f in frames}
        chapters: list[Chapter] = [Chapter(0, "", 0, 0) for _ in chunks]  # 占位保序
        failures: list[str] = []
        done = 0
        workers = max(1, min(int(workers or 2), len(chunks)))

        def work(chunk: Chunk) -> Chapter:
            if cancelled is not None and cancelled():
                raise Cancelled("报告生成被取消")
            try:
                payload = llm.chat_json(_chunk_prompt(chunk, template, meta, media),
                                        cancelled=cancelled)
                chapter = _norm_chapter(payload, chunk, valid_frames, media)
                return _scrub_example_bleed(chapter, chunk.transcript(limit=20000))
            except (LLMError, Cancelled) as exc:
                if isinstance(exc, Cancelled):
                    raise
                chapter = Chapter(chunk.index, f"第 {chunk.index} 段", chunk.t_start, chunk.t_end,
                                  error=str(exc)[:160])
                return chapter

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(work, c): c for c in chunks}
            for future in as_completed(futures):
                chunk = futures[future]
                chapter = future.result()
                chapters[chunk.index - 1] = chapter
                done += 1
                if chapter.error:
                    failures.append(f"第 {chunk.index} 段：{chapter.error}")
                    say(0.85 * done / len(chunks), f"第 {chunk.index} 段失败：{chapter.error[:60]}")
                else:
                    say(0.85 * done / len(chunks),
                        f"第 {chunk.index}/{len(chunks)} 段完成：{chapter.title}")

        ok_chapters = [c for c in chapters if not c.error]
        if not ok_chapters:
            raise PipelineError(
                "所有分段都调用失败，检查 API 配置：" + (failures[0] if failures else "未知错误"))

        failures.extend(_dedupe_chapters(ok_chapters))

        say(0.88, "汇总摘要与术语表…")
        summary_payload: dict = {}
        try:
            summary_payload = llm.chat_json(_summary_prompt(ok_chapters, template, meta),
                                            cancelled=cancelled)
        except (LLMError, Cancelled) as exc:
            if isinstance(exc, Cancelled):
                raise
            failures.append(f"汇总段落失败：{str(exc)[:120]}")

        # 汇总段落同样要防串味：素材依据取各章标题/结论/要点的拼接
        source_text = " ".join(
            f"{c.title} {c.one_liner} {' '.join(c.points)} {' '.join(t['term'] for t in c.terms)}"
            for c in ok_chapters
        )

        data = ReportData(
            template=template.id,
            title=meta["title"],
            source=meta,
            summary=_clean_strings(_list(summary_payload.get("summary"), 6), source_text),
            objectives=_clean_strings(_list(summary_payload.get("objectives"), 6), source_text),
            concepts=_clean_dicts(_dicts(summary_payload.get("concepts"), ("term", "en", "explain"), 12),
                                  source_text),
            chapters=ok_chapters,
            checklist=[f"{c.title}：{c.one_liner}" for c in ok_chapters if c.one_liner][:10],
            pitfalls=[p for c in ok_chapters for p in c.pitfalls][:10],
            glossary=_clean_dicts(_dicts(summary_payload.get("glossary"), ("term", "en", "def"), 20),
                                  source_text),
            quiz=[q for c in ok_chapters for q in c.quiz][:10],
            next_steps=_clean_strings(_list(summary_payload.get("next"), 6), source_text),
            generated_by="llm",
            usage=llm.usage.to_dict(),
            warnings=failures[:6],
        )

    say(0.94, "按模板渲染…")
    meta["media"] = media.summary()
    if media.note:
        meta["media_note"] = media.note
    markdown = render_report(data, template)

    md_path = ws.root / "report.md"
    json_path = ws.root / "report.json"
    md_path.write_text(markdown, encoding="utf-8")
    json_path.write_text(json.dumps(data.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    if ws.publication:
        from .publication import fix_report_figures

        fix_report_figures(ws, md_path)
        fix_report_figures(ws, json_path)
    say(1.0, f"报告完成：{md_path.name}（{len(markdown)} 字）")

    return {
        "template": template.id,
        "template_name": template.name,
        "markdown": str(md_path),
        "json": str(json_path),
        "chapters": len(data.chapters),
        "chars": len(markdown),
        "generated_by": data.generated_by,
        "media": media.summary(),
        "media_mode": media.mode,
        "ocr_frames": sum(1 for v in media.ocr.values() if v),
        "usage": data.usage,
        "warnings": data.warnings,
    }
