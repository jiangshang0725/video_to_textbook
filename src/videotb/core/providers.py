# -*- coding: utf-8 -*-
"""Provider 目录：一个服务，多种协议形状（参考 magpie 的 providers.json）。

magpie 的关键设计：同一个 provider 同时给出

    chat        OpenAI 兼容 /v1/chat/completions
    responses   OpenAI Responses API
    anthropic   Anthropic Messages API
    gemini      Gemini generateContent
    decide      只用于路由决策的轻量端点

再加 ``client_shapes``（Originator / User-Agent 之类的客户端标识头），
这样 Claude Code、Codex、OpenCode 这些「coding plan」客户端才认。
这里照抄这套结构，字段名保持一致，方便直接搬运配置。
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

WIRES = ("chat", "responses", "anthropic", "gemini")

# 每个 provider：端点（按 wire 分）+ 默认模型 + 需要的环境变量 + 客户端标识
PROVIDERS: dict[str, dict[str, Any]] = {
    "ollama": {
        "name": "Ollama（本地）",
        "chat": "http://127.0.0.1:11434/v1",
        "anthropic": "http://127.0.0.1:11434",
        "model": "qwen3:0.6b",
        "models": ["qwen3:0.6b", "qwen2.5-coder:7b", "qwen3:8b"],
        "key_env": [],
        "website": "https://ollama.com",
    },
    "lmstudio": {
        "name": "LM Studio（本地）",
        "chat": "http://127.0.0.1:1234/v1",
        "model": "local-model",
        "key_env": [],
        "website": "https://lmstudio.ai",
    },
    "vllm": {
        "name": "vLLM / SGLang（自建）",
        "chat": "http://127.0.0.1:8000/v1",
        "model": "local-model",
        "key_env": ["VLLM_API_KEY"],
        "website": "https://docs.vllm.ai",
    },
    "deepseek": {
        "name": "DeepSeek",
        "chat": "https://api.deepseek.com/v1",
        "anthropic": "https://api.deepseek.com/anthropic",
        "model": "deepseek-chat",
        "models": ["deepseek-chat", "deepseek-reasoner"],
        "key_env": ["DEEPSEEK_API_KEY"],
        "keys_url": "https://platform.deepseek.com/api_keys",
    },
    "moonshot": {
        "name": "Kimi / Moonshot",
        "chat": "https://api.moonshot.cn/v1",
        "anthropic": "https://api.moonshot.cn/anthropic",
        "model": "kimi-k2-turbo-preview",
        "models": ["kimi-k2-turbo-preview", "kimi-latest"],
        "key_env": ["MOONSHOT_API_KEY", "KIMI_API_KEY"],
        "keys_url": "https://platform.moonshot.cn/console/api-keys",
    },
    "zhipu": {
        "name": "智谱 GLM",
        "chat": "https://open.bigmodel.cn/api/paas/v4",
        "anthropic": "https://open.bigmodel.cn/api/anthropic",
        "model": "glm-4.6",
        "models": ["glm-4.6", "glm-4.5-air"],
        "key_env": ["ZHIPUAI_API_KEY", "GLM_API_KEY"],
        "keys_url": "https://bigmodel.cn/usercenter/apikeys",
    },
    "dashscope": {
        "name": "阿里云百炼 / Qwen",
        "chat": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "models": ["qwen-plus", "qwen-max", "qwen3-coder-plus"],
        "key_env": ["DASHSCOPE_API_KEY"],
        "keys_url": "https://bailian.console.aliyun.com",
    },
    "siliconflow": {
        "name": "硅基流动",
        "chat": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen2.5-7B-Instruct",
        "models": ["Qwen/Qwen2.5-7B-Instruct", "deepseek-ai/DeepSeek-V3"],
        "key_env": ["SILICONFLOW_API_KEY"],
        "keys_url": "https://cloud.siliconflow.cn/account/ak",
    },
    "openrouter": {
        "name": "OpenRouter",
        "chat": "https://openrouter.ai/api/v1",
        "model": "anthropic/claude-sonnet-4",
        "key_env": ["OPENROUTER_API_KEY"],
        "keys_url": "https://openrouter.ai/keys",
    },
    "openai": {
        "name": "OpenAI",
        "chat": "https://api.openai.com/v1",
        "responses": "https://api.openai.com/v1",
        "model": "gpt-4.1-mini",
        "models": ["gpt-4.1-mini", "gpt-4.1"],
        "key_env": ["OPENAI_API_KEY"],
        "keys_url": "https://platform.openai.com/api-keys",
    },
    "anthropic": {
        "name": "Claude（Anthropic）",
        "anthropic": "https://api.anthropic.com",
        "chat": "https://api.anthropic.com/v1",     # 兼容网关模式下也可用
        "model": "claude-sonnet-4-5",
        "models": ["claude-sonnet-4-5", "claude-haiku-4-5"],
        "key_env": ["ANTHROPIC_API_KEY"],
        "keys_url": "https://console.anthropic.com/settings/keys",
        "wire": "anthropic",
    },
    "gemini": {
        "name": "Gemini",
        "gemini": "https://generativelanguage.googleapis.com/v1beta",
        "chat": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "models": ["gemini-2.5-flash", "gemini-2.5-pro"],
        "key_env": ["GEMINI_API_KEY", "GOOGLE_API_KEY"],
        "keys_url": "https://aistudio.google.com/apikey",
    },
    # ── coding plan（订阅型，参考 magpie 的 provider 形态）──────────
    "codex": {
        "name": "Codex 订阅（ChatGPT 计划）",
        "responses": "https://chatgpt.com/backend-api/codex",
        "model": "gpt-5.1-codex",
        "key_env": ["CODEX_API_KEY", "OPENAI_API_KEY"],
        "wire": "responses",
        "client_shapes": {
            "Originator": "Codex Desktop",
            "User-Agent": "Codex Desktop/0.171.0 (Windows)",
            "X-Codex-Beta-Features": "remote_compaction_v2",
        },
        "website": "https://chatgpt.com/codex",
    },
    "opencode-go": {
        "name": "OpenCode Go 订阅",
        "chat": "https://opencode.ai/zen/go/v1",
        "responses": "https://opencode.ai/zen/go/v1",
        "anthropic": "https://opencode.ai/zen/go",
        "gemini": "https://opencode.ai/inference/go/v1",
        "model": "deepseek-v4.1-flash",
        "models": ["deepseek-v4.1-flash", "deepseek-v4-pro", "glm-5.3", "kimi-k3", "minimax-m3"],
        "key_env": ["OPENCODE_API_KEY"],
        "keys_url": "https://opencode.ai/auth",
        "website": "https://opencode.ai/docs/go",
        # Cloudflare 会拦掉 Python-urllib 的默认 UA（1010 browser_signature_banned）
        "client_shapes": {"User-Agent": "opencode/0.6.0 (win32 x64)"},
    },
    "claude-code": {
        "name": "Claude Code 订阅",
        "anthropic": "https://api.anthropic.com",
        "model": "claude-sonnet-4-5",
        "models": ["claude-sonnet-4-5", "claude-opus-4-1"],
        "key_env": ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"],
        "wire": "anthropic",
        "client_shapes": {
            "User-Agent": "claude-cli/2.0.0 (external, cli)",
            "x-app": "cli",
            "anthropic-beta": "oauth-2025-04-20",
        },
    },
    "copilot": {
        "name": "GitHub Copilot",
        "chat": "https://api.githubcopilot.com",
        "model": "gpt-4.1",
        "key_env": ["GITHUB_TOKEN", "COPILOT_API_KEY"],
        "client_shapes": {
            "Copilot-Integration-Id": "vscode-chat",
            "Editor-Version": "vscode/1.95.0",
        },
    },
    # ── 常见第三方（magpie 同款字段，填好即可用）─────────────────
    "minimax": {
        "name": "MiniMax",
        "chat": "https://api.minimax.chat/v1",
        "model": "MiniMax-Text-01",
        "models": ["MiniMax-Text-01", "abab6.5s-chat"],
        "key_env": ["MINIMAX_API_KEY"],
        "keys_url": "https://platform.minimaxi.com/user-center/basic-information",
        "website": "https://www.minimaxi.com",
    },
    "groq": {
        "name": "Groq",
        "chat": "https://api.groq.com/openai/v1",
        "model": "llama-3.3-70b-versatile",
        "models": ["llama-3.3-70b-versatile", "qwen-2.5-32b"],
        "key_env": ["GROQ_API_KEY"],
        "keys_url": "https://console.groq.com/keys",
    },
    "xai": {
        "name": "xAI Grok",
        "chat": "https://api.x.ai/v1",
        "model": "grok-4",
        "models": ["grok-4", "grok-3-mini"],
        "key_env": ["XAI_API_KEY", "GROK_API_KEY"],
        "keys_url": "https://console.x.ai",
    },
    "mistral": {
        "name": "Mistral",
        "chat": "https://api.mistral.ai/v1",
        "model": "mistral-large-latest",
        "models": ["mistral-large-latest", "mistral-small-latest"],
        "key_env": ["MISTRAL_API_KEY"],
        "keys_url": "https://console.mistral.ai/api-keys",
    },
}

WIRE_HINTS = (
    ("anthropic", "anthropic"),
    ("generativelanguage", "gemini"),
    ("/responses", "responses"),
)


def provider_of(base_url: str) -> str:
    """按 base_url 猜是哪个 provider（host 精确匹配，避免 evil10.example 冒充 10.x）。"""
    raw = (base_url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw if "://" in raw else "http://" + raw)
    host = (parsed.hostname or "").lower()
    for pid, meta in PROVIDERS.items():
        for wire in WIRES:
            endpoint = str(meta.get(wire) or "").strip()
            if endpoint and raw.rstrip("/") == endpoint.rstrip("/"):
                return pid
            ep_host = (urlparse(endpoint).hostname or "").lower() if endpoint else ""
            if host and ep_host and (host == ep_host or host.endswith("." + ep_host)):
                return pid
    return ""


def detect_wire(base_url: str, model: str = "", declared: str = "auto") -> str:
    """决定用哪种协议：显式声明 > base_url 特征 > 默认 chat。"""
    if declared in WIRES:
        return declared
    url = (base_url or "").lower()
    for marker, wire in WIRE_HINTS:
        if marker in url:
            return wire
    pid = provider_of(base_url)
    if pid:
        return str(PROVIDERS[pid].get("wire") or "chat")
    return "chat"


def resolve_key(meta: dict, explicit: str = "") -> str:
    """优先级：显式传入 > 环境变量 > magpie 的 providers.json。"""
    if explicit:
        return explicit
    for name in meta.get("key_env") or []:
        value = os.environ.get(name)
        if value:
            return value
    pid = str(meta.get("id") or "")
    if pid:
        for item in (load_magpie_config().get("providers") or []):
            if str(item.get("id")) == pid and item.get("key"):
                return str(item["key"])
    return ""


def headers_for(pid: str, key: str, wire: str, session: str = "") -> dict[str, str]:
    """按 wire 生成鉴权头，再叠加 provider 的客户端标识（magpie 的 client_shapes）。"""
    meta = PROVIDERS.get(pid, {})
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        # 一定要给一个像样的 UA：urllib 默认的 Python-urllib 会被 Cloudflare 直接 403
        "User-Agent": "videotb/0.5 (local)",
    }
    if wire == "anthropic":
        if key:
            headers["x-api-key"] = key
        headers.setdefault("anthropic-version", "2023-06-01")
    elif wire == "gemini":
        if key:
            headers["x-goog-api-key"] = key
    else:
        if key:
            headers["Authorization"] = f"Bearer {key}"
    for name, value in (meta.get("client_shapes") or {}).items():
        headers[name] = str(value)
    if pid == "opencode-go":
        # 这个网关要求请求带会话 id，否则 400 MissingSessionID
        headers["x-opencode-session"] = session or "videotb-session"
        headers.setdefault("x-opencode-client", "cli")
    return headers


VISION_RE = re.compile(
    r"gpt-4o|gpt-4\.1|gpt-5|vision|gemini|claude|qwen.*vl|glm-4\.?\d*v|"
    r"grok-4|kimi.*vl|internvl|llava|pixtral", re.I)
LOCAL_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0", "192.168.", "10.", "host.docker.internal")


def _is_local(base: str) -> bool:
    return any(host in (base or "").lower() for host in LOCAL_HOSTS)


def _supports_vision(meta: dict) -> bool:
    if "vision" in meta:
        return bool(meta["vision"])
    models = " ".join([str(meta.get("model") or "")] + [str(m) for m in meta.get("models") or []])
    return bool(VISION_RE.search(models))


def preset_entry(pid: str, meta: dict) -> dict:
    """一条完整的「服务设置」：端点 + 模型 + 协议 + 密钥来源，界面拿去直接填。"""
    wire = str(meta.get("wire") or "chat")
    base = str(meta.get(wire) or meta.get("chat") or meta.get("anthropic")
               or meta.get("gemini") or meta.get("responses") or "")
    models = [str(m) for m in (meta.get("models") or []) if m] or ([meta["model"]] if meta.get("model") else [])
    key_env = [str(k) for k in (meta.get("key_env") or [])]
    key_found = ""
    for name in key_env:
        if os.environ.get(name):
            key_found = name
            break
    return {
        "id": pid,
        "name": meta.get("name") or pid,
        "base": base,
        "model": str(meta.get("model") or ""),
        "models": models,
        "wire": wire,
        "local": _is_local(base),
        "vision": _supports_vision(meta),
        "key_env": key_env,
        "key_env_found": key_found,
        "has_key": bool(resolve_key({"id": pid, **meta})),
        "keys_url": str(meta.get("keys_url") or ""),
        "website": str(meta.get("website") or meta.get("keys_url") or ""),
        "note": str(meta.get("note") or ""),
    }


def presets() -> list[dict]:
    """给界面/CLI 用的服务清单（字段与 magpie 的 providers 对齐，能直接套用）。"""
    return [preset_entry(pid, meta) for pid, meta in PROVIDERS.items()]


def suggest(base_url: str, model: str = "") -> dict:
    """用户手填 base_url 时，反查 provider 并给出推荐的协议/模型/密钥提示。"""
    pid = provider_of(base_url)
    if not pid:
        return {"id": "", "wire": detect_wire(base_url, model), "models": [],
                "local": _is_local(base_url), "vision": bool(VISION_RE.search(model or ""))}
    entry = preset_entry(pid, PROVIDERS[pid])
    entry["wire"] = detect_wire(base_url, model, "auto")
    return entry


def lookup(pid: str) -> dict:
    """按 provider id 取出端点/模型/协议/密钥（含 magpie 里配置的订阅 key）。"""
    meta = PROVIDERS.get(pid)
    if not meta:
        return {}
    entry = preset_entry(pid, meta)
    entry["key"] = resolve_key({"id": pid, **meta})
    return entry


def endpoint_for(pid: str, wire: str) -> str:
    meta = PROVIDERS.get(pid, {})
    return str(meta.get(wire) or meta.get("chat") or "")


def load_magpie_config() -> dict:
    """如果本机装了 magpie，可以直接读它的 providers 配置来扩充。"""
    path = Path.home() / ".config" / "magpie" / "providers.json"
    if not path.exists():
        return {}
    try:
        import json  # noqa: PLC0415

        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}
