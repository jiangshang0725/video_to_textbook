# -*- coding: utf-8 -*-
"""讲解文档装配：把逐页素材重排成「分章讲解」型文档。

目标结构（与人工整理的讲解文档一致）::

    # 标题：讲解文档
    > 整理说明（来源 / 时长 / 页数 / 覆盖范围 / 生成方式）
    ---
    ## 目录
    ---
    ## 一、学习地图
    ## 二、<知识模块 1>      ← 每章把若干板书页合并成连贯讲解
    ## 三、<知识模块 2>
    ...
    ## 关键公式与结论速查
    ## 术语勘误表
    ## 页面对照索引
    ## 自测题与答案要点

与 ``generation.paged_document``（页1、页2……逐页流水账）的区别：
这里**先分组、再成文**——让模型把页按知识模块合成章节，再让模型为每章写连贯讲解；
编号、目录、锚点、章末板书截图、页面对照索引全部由代码保证，不指望模型写全。

没有大模型时也产出同样的骨架（章节按页数等分，正文用逐页素材拼接），
保证「结构一致、可继续人工加工」。
"""

from __future__ import annotations

import re

from . import Cancelled, PipelineError
from . import generation as gen

LECTURE_TEMPLATE_ID = "lecture_document"

# 图片相对路径：lesson.md 在 target_output/ 下，截图在工作区根目录
IMG_DIR = "../frames/"

# 固定小节标题（模板 required_sections 与装配共用，避免两边写不一样）
SEC_MAP = "学习地图"
SEC_QUICK = "关键公式与结论速查"
SEC_TERMS = "术语表"
SEC_ERRATA = "术语勘误表"
SEC_INDEX = "页面对照索引"
SEC_QUIZ = "自测题与答案要点"

CN_DIGITS = "一二三四五六七八九十"


# ---------------------------------------------------------------- 小工具


def cn_index(n: int) -> str:
    """1 → 一，11 → 十一，23 → 二十三（够用到 99）。"""
    n = max(1, min(99, int(n)))
    if n <= 10:
        return CN_DIGITS[n - 1]
    tens, ones = divmod(n, 10)
    head = "" if tens == 1 else CN_DIGITS[tens - 1]
    return head + "十" + (CN_DIGITS[ones - 1] if ones else "")


def anchor(text: str) -> str:
    """GitHub 风格锚点：去标点、空格转连字符、小写。"""
    body = re.sub(r"[^\w\u4e00-\u9fff\- ]", "", str(text or ""))
    return body.strip().replace(" ", "-").lower()


def _squash(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _first_sentence(text: str, limit: int = 60) -> str:
    clean = _squash(text)
    if not clean:
        return ""
    parts = re.split(r"[。；！？!?;]", clean)
    first = next((p.strip() for p in parts if p.strip()), clean)
    return first[:limit]


def _clip(text: str, limit: int) -> str:
    clean = _squash(text)
    return clean if len(clean) <= limit else clean[:limit].rstrip() + "…"


def _figure(seg: dict) -> str:
    image = seg.get("image") or ""
    return f"{IMG_DIR}{image}" if image else ""


def _stamp(seg: dict) -> str:
    return str(seg.get("start_text") or "")


# ---------------------------------------------------------------- 章节计划


PLAN_SYSTEM = "你是课程结构编辑，只按给定的页号分组，不新增页号、不改页号。"
PLAN_PROMPT = """下面是一段教学视频的分页清单（共 {total} 页）。请把它们按**知识模块**合并成 {lo}~{hi} 个章节。

【分页清单】
{outline}

只输出 JSON：
{{"chapters": [{{"title": "章节标题", "pages": [1, 2, 3]}}]}}

要求：
1. 每个页号必须出现且只出现在一个章节里，顺序与素材一致；
2. 相邻页若在讲同一件事就合进一章，一个章节不少于 {min_pages} 页；
3. 标题写成名词性短语（概括这一组页的共同知识点），不要写「第一页到第三页」，不要加序号；
4. 不要输出 JSON 以外的任何文字。
"""


def _outline(segments: list[dict], notes: dict[int, str], per_page: int = 60) -> list[str]:
    lines = []
    for seg in segments:
        head = _squash(seg.get("title_hint") or "")
        note = _first_sentence(notes.get(int(seg["segment_id"]), ""), per_page)
        speech = _first_sentence(seg.get("text") or "", per_page)
        brief = head or note or speech or "（无讲解）"
        lines.append(f"- 页{seg['segment_id']} {_stamp(seg)}：{brief}")
    return lines


def _plan_by_model(segments: list[dict], notes: dict[int, str], llm,
                   *, cancelled=None) -> list[dict] | None:
    if llm is None or not segments:
        return None
    total = len(segments)
    lo = max(2, min(6, total // 4 or 2))
    hi = max(lo + 1, min(12, int(round(total / 3)) + 2))
    messages = [
        {"role": "system", "content": PLAN_SYSTEM},
        {"role": "user", "content": PLAN_PROMPT.format(
            total=total, lo=lo, hi=hi, min_pages=2,
            outline="\n".join(_outline(segments, notes)))},
    ]
    try:
        raw = llm.chat(messages, max_tokens=900, temperature=0.2, cancelled=cancelled)
        if not (raw or "").strip():
            raw = llm.chat(messages, max_tokens=1600, temperature=0.2, cancelled=cancelled)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001 - 计划失败就走确定性分组
        return None
    data = _load_json(raw)
    if not isinstance(data, dict):
        return None
    chapters = data.get("chapters")
    if not isinstance(chapters, list):
        return None
    out = []
    for item in chapters:
        if not isinstance(item, dict):
            continue
        pages = [int(p) for p in (item.get("pages") or []) if str(p).strip().lstrip("-").isdigit()]
        title = _squash(item.get("title") or "")
        if pages:
            out.append({"title": title, "pages": pages})
    return out or None


def _load_json(raw: str) -> object:
    """从模型输出里抠出第一个 JSON 对象（外面常带说明文字或围栏）。"""
    text = (raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    try:
        import json  # noqa: PLC0415

        return json.loads(text)
    except Exception:  # noqa: BLE001
        pass
    start = text.find("{")
    end = text.rfind("}")
    if 0 <= start < end:
        try:
            import json  # noqa: PLC0415

            return json.loads(text[start:end + 1])
        except Exception:  # noqa: BLE001
            return None
    return None


def _plan_fallback(segments: list[dict], per_chapter: int = 4) -> list[dict]:
    chapters: list[dict] = []
    for i in range(0, len(segments), per_chapter):
        group = segments[i:i + per_chapter]
        first = group[0]
        head = (_squash(first.get("title_hint") or "")
                or _first_sentence(first.get("text") or "", 24)
                or f"页{first['segment_id']}–页{group[-1]['segment_id']}")
        chapters.append({
            "title": head if len(head) <= 26 else head[:26],
            "pages": [int(s["segment_id"]) for s in group],
            "source": "fallback",
        })
    return chapters


JUNK_CHARS = "〈〉《》「」『』【】()（）[]{}*·•…~\"'“”‘’,，、;；:：."


def _cjk_count(text: str) -> int:
    return len(re.findall(r"[\u4e00-\u9fff]", text or ""))


def _clean_title(text: str) -> str:
    out = str(text or "").strip()
    out = re.sub(r"^[〈《「『【(\[（*·•\-\s]+", "", out)
    out = re.sub(r"[〉》」』】)\]）*·•\s]+$", "", out)
    out = re.sub(r"\s+", " ", out)
    return out.strip()


def _polish_titles(chapters: list[dict], segments: list[dict], by_id: dict[int, dict]) -> None:
    """章节标题去噪：OCR 出来的页标题多半是书名号+乱码，需要清洗。

    - 模型给的标题只做清洁（去书名号、去共同前缀）；
    - 等分兜底的章节标题直接用「第 a–b 页：<这一章首句>」，
      因为此时唯一的标题来源是 OCR 原文，照抄出来只会是乱码。
    """
    heads = [_clean_title(s.get("title_hint") or "") for s in segments]
    heads = [h for h in heads if h]
    prefix = ""
    if heads:
        first = heads[0]
        while first and all(h.startswith(first) for h in heads) and len(first) > 2:
            first = first[:-1]
        prefix = first

    for chapter in chapters:
        pages = chapter.get("pages") or [0]
        first_seg = by_id.get(pages[0]) or {}
        span = f"第 {pages[0]}–{pages[-1]} 页"

        if chapter.get("source") == "fallback":
            # 等分兜底：标题只能来自 OCR 原文，照抄就是乱码，改用「页范围 + 首句」
            lead = _first_sentence(first_seg.get("text") or "", 22)
            chapter["title"] = (f"{span}：{lead}" if lead else span).replace("|", "／")
            continue

        title = _clean_title(chapter.get("title") or "")
        while prefix and title.startswith(prefix):
            title = _clean_title(title[len(prefix):])
        title = _clean_title(title)
        if _cjk_count(title) < 2 or len(title) > 40:
            lead = _first_sentence(
                first_seg.get("title_hint") or first_seg.get("text") or "", 24)
            title = f"{span}：{lead}" if lead else span
        chapter["title"] = title.replace("|", "／")


def _number(chapters: list[dict]) -> list[dict]:
    """给章节编号并清洗标题（去序号前缀）；所有出口都过一遍。"""
    for index, chapter in enumerate(chapters, start=1):
        title = re.sub(r"^[（(]?[一二三四五六七八九十\d]+[）)．.、]\s*",
                       "", _squash(chapter.get("title") or "")).strip()
        if not title:
            pages = chapter.get("pages") or [0]
            title = f"第 {pages[0]}–{pages[-1]} 页"
        chapter["title"] = title
        chapter["number"] = index
        chapter["pages"] = sorted(int(p) for p in chapter.get("pages") or [])
    return chapters


def _normalise_plan(plan: list[dict] | None, segments: list[dict]) -> list[dict]:
    """补全、去重、排序：每个页号必须落在某个章节里。"""
    order = [int(s["segment_id"]) for s in segments]
    valid = set(order)
    if not plan:
        return _number(_plan_fallback(segments))

    seen: set[int] = set()
    chapters: list[dict] = []
    for item in plan:
        pages = []
        for page in item.get("pages") or []:
            if page in valid and page not in seen:
                seen.add(page)
                pages.append(page)
        if pages:
            chapters.append({"title": _squash(item.get("title") or ""), "pages": pages,
                             "source": item.get("source") or "model"})

    missing = [p for p in order if p not in seen]
    if missing:
        if not chapters:
            return _number(_plan_fallback(segments))
        # 漏掉的页塞进「页号最近」的那一章，保持阅读顺序
        for page in missing:
            target = min(chapters,
                         key=lambda c: min(abs(page - p) for p in c["pages"]))
            target["pages"].append(page)

    for chapter in chapters:
        chapter["pages"].sort()
    chapters.sort(key=lambda c: min(c["pages"]))

    if len(chapters) == 1 and len(segments) >= 8:
        return _number(_plan_fallback(segments))

    # 章数过多时把尾部合并，避免目录失控
    if len(chapters) > 12:
        head = chapters[:11]
        tail = chapters[11:]
        head.append({
            "title": tail[0].get("title") or "综合",
            "pages": sorted(p for c in tail for p in c["pages"]),
        })
        chapters = head

    return _number(chapters)


# ---------------------------------------------------------------- 章节正文


CHAPTER_SYSTEM = ("你是严谨的教材编辑，把同一知识模块的若干板书页合并成一段连贯讲解；"
                  "只依据给定素材写，不编造素材里没有的公式、数字与结论。")
CHAPTER_PROMPT = """这一章叫「{title}」，覆盖第 {pages} 页（{span}）。

【每页素材】（画面文字来自 OCR，语音来自转写，都可能有个别错字）
{materials}

请写这一章的讲解正文：
1. 3~8 段连贯的书面语。开篇一句说清这一章要解决什么问题，然后依次讲概念、推导、结论；
2. 公式用 LaTeX：行内 $...$，独立公式用 $$...$$，不要用代码块包公式；
3. 推导要写清「为什么可以这样变形」，不要只丢结论；
4. 素材里明显认错的术语可以按上下文纠正；拿不准就写「需要人工检查」；
5. 允许用 `### 小标题` 分层，但不要写 `##` 级标题、不要插图、不要列时间戳清单；
6. 正文最后另起一行写 `**本章要点**`，下面用 `- ` 列 2~4 条可背的结论（照 d2l 教材的「小结」习惯）；
7. 只输出这一章的正文，不要开场白、不要重复章节名。
"""


def _chapter_materials(pages: list[dict], notes: dict[int, str],
                       screen_limit: int = 300, speech_limit: int = 600) -> str:
    blocks = []
    for seg in pages:
        note = notes.get(int(seg["segment_id"]), "")
        blocks.append(
            f"### 页{seg['segment_id']}（{_stamp(seg)} - {seg.get('end_text', '')}）\n"
            f"画面文字：{_clip(seg.get('screen_text') or '', screen_limit) or '（这一页没有识别到文字）'}\n"
            f"讲解原话：{_clip(seg.get('text') or '', speech_limit) or '（这一页没有讲解）'}\n"
            f"逐页初稿：{_clip(note, 260) or '（无）'}"
        )
    return "\n\n".join(blocks)


def _clean_chapter(text: str) -> str:
    """去掉模型爱加的 H2、插图、思考块与客套开场。"""
    text = str(text or "")
    text = re.sub(r"(?is)<think>.*?</think>", "", text)
    text = re.sub(r"(?m)^\s*/?think\s*$", "", text)
    text = re.sub(r"^```(?:markdown|md)?\s*\n", "", text.strip())
    text = re.sub(r"\n```\s*$", "", text)
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", text)
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue                      # 章节/小节标题由代码给，模型写的标题一律丢
        if re.match(r"^(好的|当然|以下是|下面是|这是).{0,20}[：:，,]?$", stripped):
            continue
        lines.append(line.rstrip())
    out = "\n".join(lines)
    out = re.sub(r"\n{3,}", "\n\n", out).strip()
    # 模型常用 LaTeX 的 \[ \] / \( \) 定界符：统一成 $$/$，否则转 PDF 会当普通文本转义。
    # 表格单元格里只能用行内 $…$，否则会把表格拆坏。
    out = re.sub(r"(?m)^(\|[^\n]*?)\\\[([^\n]+?)\\\]", lambda m: m.group(1) + "$" + m.group(2).strip() + "$", out)
    out = re.sub(r"\\\[([\s\S]+?)\\\]", lambda m: "$$\n" + m.group(1).strip() + "\n$$", out)
    out = re.sub(r"\\\((.+?)\\\)", lambda m: "$" + m.group(1).strip() + "$", out)
    return out


def _chapter_fallback(pages: list[dict], notes: dict[int, str]) -> str:
    """模型没写出来时的兜底：把这一组页的素材按页拼成段落（不假装是重写稿）。"""
    paragraphs = []
    for seg in pages:
        note = notes.get(int(seg["segment_id"]), "") or _clip(seg.get("text") or "", 220)
        if not note:
            continue
        paragraphs.append(f"（页{seg['segment_id']} · {_stamp(seg)}）{note.strip()}")
    return "\n\n".join(paragraphs) or "本章素材不足，建议对照这一组板书截图补看。"


ESSENTIALS_RE = re.compile(r"(?m)^\s*(?:\*\*)?本章要点(?:\*\*)?\s*[:：]?\s*$")

ESSENTIALS_SYSTEM = "你是教材编辑，只做压缩，不改写事实、不新增内容。"
ESSENTIALS_PROMPT = """请把下面这一章的正文压缩成「本章要点」：3 条以内的 `- ` 列表，
每条一句话、可背、不重复标题。只输出列表，不要别的内容。

【本章正文】
{body}
"""


def _essentials_from_model(llm, body: str, *, cancelled=None) -> str:
    """模型写正文时没带「本章要点」→ 单独要一次（只压缩，不新增）。"""
    text = (body or "").strip()
    if not text:
        return ""
    try:
        raw = _ask(llm, ESSENTIALS_SYSTEM,
                   ESSENTIALS_PROMPT.format(body=text[:3000]),
                   max_tokens=260, temperature=0.2, cancelled=cancelled)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001
        return ""
    bullets = [ln.strip() for ln in raw.splitlines()
               if ln.strip().startswith(("-", "*", "•"))][:4]
    return "**本章要点**\n" + "\n".join(bullets) if bullets else ""


def _split_essentials(text: str) -> tuple[str, str]:
    """把章末「本章要点」拆出来单独排版（模型偶尔写、偶尔不写）。"""
    raw = str(text or "")
    match = ESSENTIALS_RE.search(raw)
    if not match:
        return raw.strip(), ""
    body = raw[:match.start()].rstrip()
    tail = raw[match.end():]
    bullets = [ln.strip() for ln in tail.splitlines()
               if ln.strip().startswith(("-", "*", "•"))][:6]
    if not bullets:
        return body, ""
    return body, "**本章要点**\n" + "\n".join(bullets)


def _footer(index: dict, llm, *, export_label: str, now: str, warnings: list[str]) -> list[str]:
    """文末「来源与许可」：写清素材、生成方式、格式出处（开源教材的惯例）。"""
    model = getattr(getattr(llm, "cfg", None), "model", "") or ""
    source = index.get("title") or "（未命名素材）"
    lines = [
        "### 附：来源与许可", "",
        f"- **素材**：`{source}` 的音视频；逐页截图 + Whisper 转写 + 画面 OCR。"
        "截图版权归原作者，本文档仅作学习整理。",
        f"- **生成**：videotb · {'模型 ' + model if model else '离线规则整理'}"
        f" · {now} · 导出 {export_label}。标注「需要人工检查」处请对照板书截图。",
        "- **格式**：分章讲解 + 术语表 + 勘误 + 索引 + Knowledge Check 的写法，"
        "参考 d2l-zh、ML-For-Beginners、generative-ai-for-beginners、pytorch/tutorials、"
        "openmlsys、jupyter-book 六个开源项目，出处与许可见 `docs/格式参考来源.md`。",
        "- **引用**：本文档不著录外部文献；确需引用请回到原始视频/论文核对原文。",
    ]
    if warnings:
        lines += ["- **本次生成提示**："] + [f"  - {w}" for w in warnings]
    return lines + [""]


# ---------------------------------------------------------------- 固定小节


MAP_SYSTEM = "你是教材编辑，只依据给定信息写字，不编造具体数字与结论。"
MAP_PROMPT = """下面是一段教学视频的分章计划。请写一节「{section}」。

【课程信息】
{info}

【章节计划】
{plan}

要求（照开源教材的惯例：先给目标，再给主线）：
1. 先用 `**你将能够**` 起一行，下面用 `- ` 列 2~4 条可检验的能力（"解释…""推出…""判断…"）；
2. 空一行，再写 2~4 句：第一句说清这一讲要解决什么问题，然后给出一条主线（概念怎么推进）；
3. 如果全片有贯穿始终的判定规则、统一视角或推导套路，点出来；
4. 只输出正文，不要标题、不要客套话。
"""

QUICK_SYSTEM = "你是教材编辑，只从给定正文里抽取结论，不新增内容。"
QUICK_PROMPT = """请从下面的讲解正文里抽出「{section}」。

【讲解正文】
{body}

要求：
1. 按主题分 2~5 组；每组用 Markdown 表格或列表；
2. 公式用 LaTeX；只抽正文里出现过的公式与结论，不要新增；
3. 每条后面给一句话说明它用来干什么；
4. 只输出这一节正文，不要重复标题。
"""

ERRATA_SYSTEM = "你是严谨的校对员，只标出能确定判断的错词，不臆造术语。"
ERRATA_PROMPT = """下面是教学视频的画面 OCR 文字与整理后的正文。
请产出两小节：先「术语表」，再「术语勘误表」。

【各页画面文字】
{screens}

【整理后的正文摘要】
{body}

输出格式（严格按这两个三级标题，标题后空一行）：

### 术语表
| 术语 | 英文 / 别名 | 含义 | 首见 |
|---|---|---|---|
| … | … | 一句话解释 | 页N 或 时间戳 |

### 术语勘误表
| 原始写法 | 正确术语 | 判断依据 |
|---|---|---|
| … | … | 页N / 时间戳 |

要求：
1. 术语表收 5~12 个**正文里真出现过**的关键术语；没有英文名就留空，不要编；
2. 勘误表只写你能确认的 OCR/转写错词，宁缺勿滥；两表都没有内容就整节不写；
3. 不要输出除这两张表以外的内容。
"""

QUIZ_SYSTEM = "你是出题老师，只考给定正文里的内容。"
QUIZ_PROMPT = """请根据下面的讲解正文出 {count} 道自测题，覆盖每一章（Knowledge check 风格）。

【讲解正文】
{body}

要求：
1. 题目要能被正文检验（概念辨析、公式推导、结论应用），不要考背诵细节；
2. 编号 1..N；每题三行：题干、`**答案要点**：…`、`**解析**：…`（解析说清为什么，别重复答案）；
3. 最后一行给 `> **进阶**：…`，指出一个值得继续深挖的方向（可选，正文没依据就不写）；
4. 只输出题目，不要重复标题、不要客套话。
"""


def _body_digest(chapters: list[dict], limit: int = 900) -> str:
    blocks = []
    for chapter in chapters:
        text = _clip(chapter.get("text") or "", limit)
        blocks.append(f"## {chapter['title']}\n{text}")
    return "\n\n".join(blocks)


def _ask(llm, system: str, prompt: str, *, max_tokens: int, temperature: float,
         cancelled=None) -> str:
    """一次调用；正文空（推理模型常把 token 花在思考上）就加倍预算重试一次。"""
    messages = [{"role": "system", "content": system},
                {"role": "user", "content": prompt}]
    for budget in (max_tokens, int(max_tokens * 1.8)):
        raw = llm.chat(messages, max_tokens=budget, temperature=temperature,
                       cancelled=cancelled)
        if (raw or "").strip():
            return raw
    return ""


def _map_section(info: dict, chapters: list[dict], llm, *, cancelled=None) -> str:
    """「学习地图」：模型写；没模型就按章节计划列一份。"""
    fallback = _map_fallback(chapters)
    if llm is None:
        return fallback
    plan_lines = []
    for chapter in chapters:
        pages = chapter["pages"]
        lead = _first_sentence(chapter.get("text") or chapter.get("lead") or "", 70)
        plan_lines.append(f"- 第{cn_index(chapter['number'])}章《{chapter['title']}》"
                          f"（页{pages[0]}–页{pages[-1]}）：{lead or '（待补）'}")
    try:
        raw = _ask(llm, MAP_SYSTEM, MAP_PROMPT.format(
            section=SEC_MAP, info=info["text"], plan="\n".join(plan_lines)),
            max_tokens=700, temperature=0.3, cancelled=cancelled)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001
        return fallback
    text = _clean_chapter(raw)
    return text or fallback


def _map_fallback(chapters: list[dict]) -> str:
    lines = ["**你将能够**"]
    for chapter in chapters[:4]:
        lines.append(f"- 说清《{chapter['title']}》这一组板书要解决的问题与结论")
    if len(chapters) > 4:
        lines.append(f"- 把剩余 {len(chapters) - 4} 章按顺序串成一条完整的推导链")
    lines += ["", f"本讲共 {len(chapters)} 章，按知识模块把板书页合并后重排，章节顺序即讲解顺序。"]
    for chapter in chapters:
        pages = chapter["pages"]
        lead = _first_sentence(chapter.get("text") or "", 46)
        lines.append(f"- 第{cn_index(chapter['number'])}章《{chapter['title']}》"
                     f"（页{pages[0]}–页{pages[-1]}）：{lead or '待补'}")
    lines.append("- 每章末尾标出对应的板书页与时间戳，便于回看原视频。")
    return "\n".join(lines)


def _quick_section(chapters: list[dict], llm, *, cancelled=None) -> str:
    fallback = _quick_fallback(chapters)
    if llm is None:
        return fallback
    try:
        raw = _ask(llm, QUICK_SYSTEM, QUICK_PROMPT.format(
            section=SEC_QUICK, body=_body_digest(chapters, 800)),
            max_tokens=1200, temperature=0.25, cancelled=cancelled)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001
        return fallback
    text = _clean_chapter(raw)
    return text or fallback


def _quick_fallback(chapters: list[dict]) -> str:
    lines = ["| 章 | 覆盖页 | 一句话结论 |", "|---|---|---|"]
    for chapter in chapters:
        pages = chapter["pages"]
        lead = _first_sentence(chapter.get("text") or "", 50) or "待补"
        lines.append(f"| {cn_index(chapter['number'])}、{chapter['title']} | "
                     f"页{pages[0]}–页{pages[-1]} | {lead} |")
    return "\n".join(lines)


def _split_tables(text: str) -> tuple[str, str]:
    """把「### 术语表 / ### 术语勘误表」切开；拿不到就当成勘误表。"""
    raw = str(text or "")
    glossary, errata = "", ""
    marker_g = re.search(r"^#{0,3}\s*术语表\s*$", raw, re.M)
    marker_e = re.search(r"^#{0,3}\s*术语勘误表\s*$", raw, re.M)
    if marker_g and marker_e and marker_g.end() <= marker_e.start():
        glossary = raw[marker_g.end():marker_e.start()]
        errata = raw[marker_e.end():]
    elif marker_e:
        errata = raw[marker_e.end():]
    elif marker_g:
        glossary = raw[marker_g.end():]
    else:
        errata = raw
    glossary, errata = _clean_chapter(glossary), _clean_chapter(errata)
    # 两节都必须是表格：模型跑偏写成长文说明时宁可不写（空节会被上层跳过）
    if "|" not in glossary:
        glossary = ""
    if "|" not in errata:
        errata = ""
    return glossary, errata


def _errata_section(segments: list[dict], chapters: list[dict], llm, *, cancelled=None) -> tuple[str, str]:
    """返回 (术语表, 术语勘误表)；拿不到表就返回空对，上层整节省略。"""
    if llm is None:
        return "", ""
    screens = []
    for seg in segments[:24]:
        text = _clip(seg.get("screen_text") or "", 90)
        if text:
            screens.append(f"- 页{seg['segment_id']}（{_stamp(seg)}）：{text}")
    prompt = ERRATA_PROMPT.format(
        screens="\n".join(screens) or "（没有识别到画面文字）",
        body=_body_digest(chapters, 400))
    for _attempt in (1, 2):
        try:
            raw = _ask(llm, ERRATA_SYSTEM, prompt, max_tokens=1100,
                       temperature=0.2, cancelled=cancelled)
        except Cancelled:
            raise
        except Exception:  # noqa: BLE001
            return "", ""
        glossary, errata = _split_tables(raw)
        if glossary or errata:
            return glossary, errata
    return "", ""


def _glossary_from_model(chapters: list[dict], llm, *, cancelled=None) -> str:
    """术语表单独兜底：正文里一定有术语，模型一次不给就再要一次（只要表格）。"""
    if llm is None:
        return ""
    prompt = ("请从下面的讲解正文里抽出 5~12 个关键术语，做成一张表，"
              "列：术语 | 英文/别名 | 含义 | 首见。\n"
              "没有英文名就留空，不要编造；只输出表格。\n\n【正文】\n"
              + _body_digest(chapters, 800))
    try:
        raw = _ask(llm, "你是教材编辑，只做抽取，不新增概念。", prompt,
                   max_tokens=900, temperature=0.2, cancelled=cancelled)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001
        return ""
    text = _clean_chapter(raw)
    return text if "|" in text else ""


def _quiz_section(chapters: list[dict], llm, count: int = 8, *, cancelled=None) -> str:
    fallback = _quiz_fallback(chapters)
    if llm is None:
        return fallback
    try:
        raw = _ask(llm, QUIZ_SYSTEM, QUIZ_PROMPT.format(
            count=max(4, min(12, count)), body=_body_digest(chapters, 700)),
            max_tokens=1400, temperature=0.35, cancelled=cancelled)
    except Cancelled:
        raise
    except Exception:  # noqa: BLE001
        return fallback
    text = _clean_chapter(raw)
    return text or fallback


def _quiz_fallback(chapters: list[dict]) -> str:
    lines = []
    for index, chapter in enumerate(chapters, start=1):
        lead = _first_sentence(chapter.get("text") or "", 60) or "（正文待补）"
        lines.append(f"{index}. **{chapter['title']}**这一章要解决的问题是什么？")
        lines.append(f"   **答案要点**：{lead}")
    return "\n".join(lines)


# ---------------------------------------------------------------- 页面对照索引


def _index_section(segments: list[dict], notes: dict[int, str]) -> str:
    lines = ["| 页 | 时间 | 本页要点 | 截图 |", "|---|---|---|---|"]
    for seg in segments:
        note = _first_sentence(notes.get(int(seg["segment_id"]), ""), 40)
        head = _first_sentence(seg.get("title_hint") or "", 40)
        speech = _first_sentence(seg.get("text") or "", 40)
        brief = note or head or speech or "（无讲解）"
        # 模型偶尔给整段带引用/标题的文本，表格单元格里要清干净
        brief = re.sub(r"^[>#*\-\s]+", "", brief).replace("|", "／").strip()
        figure = _figure(seg)
        pic = f"[图]({figure})" if figure else "—"
        lines.append(f"| {seg['segment_id']} | {_stamp(seg)} | {brief} | {pic} |")
    return "\n".join(lines)


# ---------------------------------------------------------------- 装配


def build(index: dict, route_result: dict, llm, *, workers: int = 2,
          page_tokens: int = 420, temperature: float = 0.25,
          thinking_off: bool = False, overview_call: bool = True,
          export_label: str = "Markdown", now: str = "",
          progress=None, cancelled=None) -> tuple[str, list[str], dict]:
    """生成讲解文档正文，返回 (markdown, warnings, meta)。"""
    segments = index.get("segments") or []
    if not segments:
        raise PipelineError("没有素材页，无法生成讲解文档")

    warnings: list[str] = []
    say = progress or (lambda frac, msg: None)

    # ① 逐页初稿（素材：每页一段短解说；这只是中间产物，不进最终文档）
    notes: dict[int, str] = {}
    page_errors: list[str] = []
    if llm is not None:
        failed = 0
        try:
            notes, failed = gen.write_pages(
                index, llm, workers=workers, page_tokens=page_tokens,
                temperature=temperature, thinking_off=thinking_off,
                cancelled=cancelled, errors=page_errors)
            if failed:
                warnings.append(f"{failed}/{len(segments)} 页逐页初稿没产出，"
                                "这些页在章节里用原话整理")
        except Cancelled:
            raise
        except Exception as exc:  # noqa: BLE001
            failed = len(segments)
            page_errors.append(f"{type(exc).__name__}: {exc}"[:300])
            warnings.append(f"逐页初稿失败，改为直接用原话拼章节：{str(exc)[:80]}")
        if not notes and failed >= len(segments):
            # 一页都没写出来 = 模型不可用；显式要报告时应当报错，而不是静默降级。
            # 错误里带上底层原因（401/404/超时/连不上），否则用户不知道改哪一项。
            raise PipelineError(gen.no_output_message(page_errors))
    else:
        warnings.append("未调用大模型：章节正文由逐页素材拼接，结构完整但未做语义重写")

    # ② 章节目录：模型分组，失败则按页数等分
    say(0.55, "划分章节…")
    plan = _plan_by_model(segments, notes, llm, cancelled=cancelled)
    if plan is None and llm is not None:
        warnings.append("章节划分没拿到合法 JSON，已按页数等分兜底")
    chapters = _normalise_plan(plan, segments)
    by_id = {int(seg["segment_id"]): seg for seg in segments}
    _polish_titles(chapters, segments, by_id)

    # ③ 逐章写正文（并发）
    say(0.60, f"按章写讲解：{len(chapters)} 章")
    chapter_tokens = max(800, min(2400, int(page_tokens) * 3))

    def write_chapter(chapter: dict) -> dict:
        if cancelled and cancelled():
            raise Cancelled()
        if llm is None:
            chapter["text"] = _chapter_fallback(
                [by_id[p] for p in chapter["pages"] if p in by_id], notes)
            return chapter
        materials = _chapter_materials(
            [by_id[p] for p in chapter["pages"] if p in by_id], notes)
        prompt = CHAPTER_PROMPT.format(
            title=chapter["title"],
            pages="、".join(f"页{p}" for p in chapter["pages"]),
            span=f"{_stamp(by_id[chapter['pages'][0]])} - "
                 f"{by_id[chapter['pages'][-1]].get('end_text', '')}",
            materials=materials)
        messages = [{"role": "system", "content": CHAPTER_SYSTEM},
                    {"role": "user", "content": prompt}]
        if thinking_off:
            messages[0]["content"] += "\n/no_think"
        text = ""
        for budget in (chapter_tokens, int(chapter_tokens * 1.8)):
            try:
                raw = llm.chat(messages, max_tokens=budget,
                               temperature=temperature, cancelled=cancelled)
                text = _clean_chapter(raw)
            except Cancelled:
                raise
            except Exception:  # noqa: BLE001 - 单章失败不影响其余章
                text = ""
            if text:
                break
        model_wrote = bool(text)
        if not text:
            warnings.append(f"第{cn_index(chapter['number'])}章《{chapter['title']}》"
                            "模型没产出正文（推理模型可能把 token 花在思考上，"
                            "可换非推理模型或调大预算），已用原话兜底")
            text = _chapter_fallback(
                [by_id[p] for p in chapter["pages"] if p in by_id], notes)
        body, essentials = _split_essentials(text)
        if not essentials and model_wrote and body:
            essentials = _essentials_from_model(llm, body, cancelled=cancelled)
        chapter["text"] = body
        chapter["essentials"] = essentials
        return chapter

    from concurrent.futures import ThreadPoolExecutor  # noqa: PLC0415

    done = {"n": 0}
    with ThreadPoolExecutor(max_workers=max(1, min(4, workers))) as pool:
        for chapter in pool.map(write_chapter, chapters):
            done["n"] += 1
            say(0.60 + 0.20 * done["n"] / max(1, len(chapters)),
                f"按章写讲解 {done['n']}/{len(chapters)}")

    # ④ 固定小节
    say(0.84, "写速查表、术语表与自测题…")
    model_name = getattr(getattr(llm, "cfg", None), "model", "") or ""
    info = _info_block(index, segments, export_label=export_label,
                       now=now, model=model_name)
    map_text = (_map_section(info, chapters, llm, cancelled=cancelled)
                if overview_call else _map_fallback(chapters))
    quick_text = (_quick_section(chapters, llm, cancelled=cancelled)
                  if overview_call else _quick_fallback(chapters))
    if overview_call:
        glossary_text, errata_text = _errata_section(segments, chapters, llm, cancelled=cancelled)
        if not glossary_text:
            glossary_text = _glossary_from_model(chapters, llm, cancelled=cancelled)
    else:
        glossary_text, errata_text = "", ""
    quiz_text = (_quiz_section(chapters, llm, cancelled=cancelled)
                 if overview_call else _quiz_fallback(chapters))

    # ⑤ 装配：只排真有内容的小节（空节不占编号）
    blocks: list[tuple[str, str]] = [(SEC_MAP, map_text)]
    for chapter in chapters:
        body = (chapter.get("text") or "").strip()
        if chapter.get("essentials"):
            body += "\n\n" + chapter["essentials"]
        first = by_id.get(chapter["pages"][0])
        figure = _figure(first) if first else ""
        if figure:
            body += f"\n\n> 板书：页{first['segment_id']} · {_stamp(first)} ｜ ![]({figure})"
        blocks.append((chapter["title"], body))
    for name, text in ((SEC_QUICK, quick_text), (SEC_TERMS, glossary_text),
                       (SEC_ERRATA, errata_text)):
        if (text or "").strip():
            blocks.append((name, text))
    blocks.append((SEC_INDEX, f"共 {len(segments)} 页，按板书翻页切分；"
                              f"截图在工作区 `frames/` 目录。\n\n"
                              f"{_index_section(segments, notes)}"))
    if (quiz_text or "").strip():
        blocks.append((SEC_QUIZ, quiz_text))

    lines: list[str] = []
    title = index.get("title") or "课程讲解"
    doc_title = title if title.endswith("讲解文档") else f"{title}：讲解文档"
    lines += [f"# {doc_title}", ""]
    lines += info["quote"]
    lines += ["---", "", "## 目录", ""]
    headings = [f"{cn_index(i)}、{name}" for i, (name, _t) in enumerate(blocks, start=1)]
    for heading in headings:
        lines.append(f"- [{heading}](#{anchor(heading)})")
    lines += ["", "---", ""]
    for heading, (_name, text) in zip(headings, blocks):
        lines += [f"## {heading}", "", (text or "").strip(), "", "---", ""]

    # 附：来源与许可（页脚）
    lines += _footer(index, llm, export_label=export_label, now=now, warnings=warnings)

    meta = {"chapters": len(chapters), "sections": len(blocks),
            "plan": [{"title": c["title"], "pages": c["pages"]} for c in chapters]}
    return "\n".join(lines).rstrip() + "\n", warnings, meta


def _info_block(index: dict, segments: list[dict], *, export_label: str = "",
                now: str = "", model: str = "") -> dict:
    """文件头：一句话说明 + 元信息表（开源教材 README 的惯例：先交代全貌再进正文）。"""
    first, last = segments[0], segments[-1]
    pages = len(segments)
    frames = int(index.get("frame_count") or 0)
    duration = index.get("duration_text") or ""
    covered = f"{_stamp(first)} – {last.get('end_text', '')}"
    source = index.get("title") or "（未命名）"
    table = ["| 项 | 值 |", "|---|---|",
             f"| 源视频 | {source} |",
             f"| 时长 | {duration or '未知'} |",
             f"| 板书 | {pages} 页（截图 {frames} 张） |",
             f"| 覆盖范围 | {covered} |"]
    if export_label:
        table.append(f"| 导出 | {export_label} |")
    if now:
        table.append(f"| 生成 | {model or '离线规则整理'} · {now} |")
    quote = [
        f"> **整理说明**：这一讲把 {pages} 页板书素材（语音转写 + 画面 OCR）"
        "按知识模块重排为分章讲解：同一模块的若干页合并成连贯正文，章末给出板书截图与本章要点；"
        "文末附公式速查、术语表、术语勘误、页面对照索引与自测题。",
        "",
    ] + table + [""]
    text = (f"- 标题：{source}\n- 时长：{duration} ｜ 板书 {pages} 页 ｜ 截图 {frames} 张\n"
             f"- 覆盖范围：{covered}")
    return {"quote": quote, "text": text}
