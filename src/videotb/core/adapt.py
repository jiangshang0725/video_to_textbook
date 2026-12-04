# -*- coding: utf-8 -*-
"""模型档位：按模型名判断它有多大，再决定怎么让它干活。

现实教训：同一个提示词，DeepSeek 能写出教材，0.6B 只会写「这一页在讲什么」还漏章节。
所以不指望「一个提示词走天下」，而是按档位换策略：

    tiny   ≤1.5B（0.5b/0.6b/nano/tiny）：逐页写 2~3 句，素材狠裁，温度低，多并行
    small  ≤8B（7b/8b/flash/mini/haiku）  ：逐页写 3~5 句，素材适度裁
    medium ≤32B                           ：页数多才分页，否则整篇
    large  云端旗舰                        ：整篇一次成文，素材给全

档位是可以被显式覆盖的（``report_profile`` 配置 / ``--profile``），因为模型名不总是可解析。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

TIERS = ("tiny", "small", "medium", "large")

_SIZE_RE = re.compile(r"(\d+(?:\.\d+)?)\s*b(?![a-z])")
_TINY_HINTS = ("0.5b", "0.6b", "1b-", "-1b", "1.5b", "nano", "tiny", "lite", "phi")
_SMALL_HINTS = ("7b", "8b", "9b", "flash", "haiku", "small", "mini", "air")
_LARGE_HINTS = ("gpt-5", "gpt-6", "gpt-4.1", "opus", "sonnet", "deepseek-chat", "deepseek-reasoner",
                "qwen-max", "qwen3.8", "glm-4.6", "glm-5", "kimi-k2", "kimi-k3", "minimax-m",
                "grok-4", "claude-3.7", "pro")


@dataclass
class Profile:
    tier: str = "medium"
    paged: bool = True
    page_chars: int = 1200        # 每页送进模型的字数
    page_tokens: int = 600        # 每页输出上限
    total_tokens: int = 4000      # 整篇输出上限
    max_pages: int = 40           # 最多用多少页
    temperature: float = 0.3
    workers: int = 3
    trim_prompt: bool = False     # 是否精简提示词（弱模型容易被长提示词带跑）
    overview_call: bool = True    # 是否额外让模型写「学习目标/复习提纲」等小节
    thinking_off: bool = False    # qwen3 一类带思考块的模型：加 /no_think 省 token
    note: str = ""

    def describe(self) -> str:
        return (f"{self.tier}｜{'分页' if self.paged else '整篇'}｜每页 {self.page_chars} 字 / "
                f"{self.page_tokens} token｜最多 {self.max_pages} 页")


def detect(model: str = "", base_url: str = "") -> Profile:
    name = (model or "").lower()
    base = (base_url or "").lower()

    size = 0.0
    match = _SIZE_RE.search(name)
    if match:
        size = float(match.group(1))

    local = any(h in base for h in ("127.0.0.1", "localhost", "192.168", "10."))
    # 云端模型名里的 flash 往往只是「快版旗舰」，不该按小模型处理；
    # 真正的小尺寸标记是 mini / haiku / nano / lite。
    smallish = any(h in name for h in ("mini", "haiku", "nano", "lite"))
    flagship = any(h in name for h in ("opus", "pro", "max"))

    tier = ""
    if size and size <= 1.5:
        tier = "tiny"
    elif any(h in name for h in _TINY_HINTS) and not any(h in name for h in ("gpt", "claude")):
        tier = "tiny"
    elif smallish and not flagship:
        tier = "small"          # gpt-4.1-mini / gemini-flash / claude-haiku 都算小模型档
    elif size and size <= 9:
        tier = "small"
    elif size and size <= 32:
        tier = "medium"
    elif any(h in name for h in _LARGE_HINTS):
        tier = "large"
    else:
        tier = "medium" if local else "large"

    return _profile_for(tier, name)


def _profile_for(tier: str, name: str = "") -> Profile:
    if tier == "tiny":
        return Profile(tier="tiny", paged=True, page_chars=600, page_tokens=400,
                       total_tokens=1200, max_pages=20, temperature=0.2, workers=2,
                       trim_prompt=True, overview_call=False, thinking_off=_thinks(name),
                       note="弱模型：只让它写单页短句，结构全靠代码装配")
    if tier == "small":
        return Profile(tier="small", paged=True, page_chars=900, page_tokens=520,
                       total_tokens=2000, max_pages=30, temperature=0.25, workers=3,
                       trim_prompt=True, overview_call=True, thinking_off=_thinks(name),
                       note="中小模型：分页写解说，其余小节允许兜底")
    if tier == "large":
        return Profile(tier="large", paged=False, page_chars=1500, page_tokens=1400,
                       total_tokens=8000, max_pages=60, temperature=0.35, workers=2,
                       trim_prompt=False, overview_call=True, thinking_off=False,
                       note="强模型：整篇成文，素材给全")
    return Profile(tier="medium", paged=True, page_chars=1200, page_tokens=600,
                   total_tokens=4000, max_pages=40, temperature=0.3, workers=3,
                   trim_prompt=False, overview_call=True, thinking_off=_thinks(name),
                   note="中等模型：页数多时分页，否则整篇")


def _thinks(model: str) -> bool:
    name = (model or "").lower()
    if "thinking" in name or "reason" in name:
        return False
    return bool(re.search(r"qwen3|koda|deepseek-r1", name))


def for_tier(tier: str) -> Profile:
    return _profile_for(tier if tier in TIERS else "medium")


def shrink_materials(compact: dict, profile: Profile) -> dict:
    """按档位裁剪素材：弱模型只留最关键的信息，别把上下文塞满。"""
    if not profile.trim_prompt:
        return compact
    segments = []
    for seg in compact.get("segments", [])[: profile.max_pages]:
        segments.append({
            "page": seg.get("page"),
            "time": seg.get("time"),
            "page_title": (seg.get("page_title") or "")[:40],
            "page_image": seg.get("page_image") or "",
            "screen_text": (seg.get("screen_text") or "")[: min(300, profile.page_chars // 2)],
            "speech": (seg.get("speech") or "")[: profile.page_chars],
        })
    out = dict(compact)
    out["segments"] = segments
    out["page_count"] = len(segments)
    return out
