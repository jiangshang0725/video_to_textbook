# -*- coding: utf-8 -*-
"""OpenAI 兼容的大模型客户端（只用标准库）。

为什么自己写：项目刻意不引入 openai/fastapi 这些依赖，本地服务（Ollama、
LM Studio、vLLM）和云端（DeepSeek、Kimi、GLM、OpenAI）用的都是同一套
``POST {base}/chat/completions`` 协议，urllib 足够。

功能：
- 自动重试（429 / 5xx / 网络抖动，指数退避）
- JSON 模式 + 宽容解析（模型爱把 JSON 包进 ```json 或加解释文字）
- 用量累计（token 花费在界面和报告附录里能看到）
- 连通性测试（列出可用模型）
"""

from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field

from . import Cancelled, PipelineError

_JSON_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.S)


class LLMError(PipelineError):
    """大模型调用失败。"""


@dataclass
class LLMConfig:
    base_url: str = "http://127.0.0.1:11434/v1"
    api_key: str = ""
    model: str = "qwen3:0.6b"
    temperature: float = 0.3
    max_tokens: int = 2500
    timeout: int = 180
    retries: int = 3
    wire: str = "auto"        # auto | chat | responses | anthropic | gemini
    provider: str = ""        # 见 core/providers.py；留空按 base_url 推断


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    calls: int = 0
    seconds: float = 0.0
    failures: int = 0

    def add(self, usage: dict | None, seconds: float, *, count_call: bool = True) -> None:
        # count_call=False：只记耗时。HTTP 层每发一次请求就 +1 会让统计翻倍
        # （一次 chat = 一次请求 + 一次计费回执），界面上的「调用次数」就对不上了。
        if count_call:
            self.calls += 1
        self.seconds += seconds
        if usage:
            self.prompt_tokens += int(usage.get("prompt_tokens") or 0)
            self.completion_tokens += int(usage.get("completion_tokens") or 0)

    def to_dict(self) -> dict:
        return {
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "seconds": round(self.seconds, 1),
            "failures": self.failures,
        }


def _clean_url(base: str) -> str:
    base = (base or "").strip().rstrip("/")
    if not base:
        raise LLMError("没有配置 API 地址（api_base）")
    if not re.match(r"^https?://", base):
        base = "http://" + base
    return base


def _strip_json(text: str) -> str:
    """从模型输出里抠出 JSON 主体。"""
    text = (text or "").strip()
    if not text:
        return ""
    fence = _JSON_FENCE.search(text)
    if fence:
        text = fence.group(1).strip()
    if text.startswith("{") and text.endswith("}"):
        return text
    # 平衡括号扫描，取第一个完整对象
    depth = 0
    start = -1
    in_str = False
    escape = False
    for i, ch in enumerate(text):
        if in_str:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                return text[start:i + 1]
    return text


class LLMClient:
    def __init__(self, config: LLMConfig) -> None:
        self.cfg = config
        self.usage = Usage()
        from .providers import detect_wire, provider_of  # noqa: PLC0415

        self.provider = config.provider or provider_of(config.base_url)
        self.wire = detect_wire(config.base_url, config.model, config.wire)
        self.session_id = uuid.uuid4().hex

    @property
    def supports_lecture_images(self) -> bool:
        return (self.provider == "opencode-go" and self.wire == "chat"
                and self.cfg.model == "deepseek-v4.1-flash")

    # ------------------------------------------------------------ 底层请求
    def _headers(self) -> dict[str, str]:
        from .providers import headers_for  # noqa: PLC0415

        headers = headers_for(self.provider, self.cfg.api_key, self.wire, self.session_id)
        headers.setdefault("Accept", "application/json")
        return headers

    def _join(self, path: str) -> str:
        base = _clean_url(self.cfg.base_url)
        if base.endswith("/v1") and path.startswith("/v1/"):
            path = path[3:]
        return base + path

    def _request(self, url: str, data: bytes, headers: dict[str, str], *,
                 timeout: int | None = None, method: str = "POST", cancelled=None, stream=False) -> dict:
        last_error = ""
        for attempt in range(1, self.cfg.retries + 1):
            if cancelled is not None and cancelled():
                raise Cancelled("任务被取消")
            req = urllib.request.Request(url, data=data if method == "POST" else None,
                                         headers=headers, method=method)
            started = time.time()
            try:
                with urllib.request.urlopen(req, timeout=timeout or self.cfg.timeout) as res:
                    if stream and res.headers.get_content_type() == "text/event-stream":
                        result = self._read_chat_stream(res, cancelled=cancelled)
                    else:
                        result = json.loads(res.read().decode("utf-8", errors="replace"))
                self.usage.add(None, time.time() - started, count_call=False)
                return result
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", errors="replace")[:400] if exc.fp else ""
                last_error = f"HTTP {exc.code} {detail}".strip()
                if exc.code in (400, 401, 403, 404):
                    if exc.code in (401, 403):
                        raise LLMError(f"鉴权失败（{exc.code}）：检查 API Key。{detail}") from exc
                    raise LLMError(f"请求被拒绝（{exc.code}）：{detail}") from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = f"连接失败：{exc}"
            except json.JSONDecodeError as exc:
                raise LLMError(f"返回不是 JSON：{exc}") from exc

            if attempt < self.cfg.retries:
                delay = min(2 ** (attempt - 1), 6)
                while delay > 0:
                    if cancelled is not None and cancelled():
                        raise Cancelled("任务被取消")
                    step = min(0.2, delay)
                    time.sleep(step)
                    delay -= step

        self.usage.failures += 1
        raise LLMError(f"{url} 调用失败：{last_error or '未知错误'}")

    def _post(self, path: str, payload: dict, *, timeout: int | None = None,
              cancelled=None, stream=False) -> dict:
        headers = self._headers()
        if stream:
            headers["Accept"] = "text/event-stream"
        return self._request(self._join(path),
                             json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                             headers, timeout=timeout, cancelled=cancelled, stream=stream)

    @staticmethod
    def _read_chat_stream(response, *, cancelled=None) -> dict:
        content = []
        usage = {}
        finish_reason = None
        for line in response:
            if cancelled is not None and cancelled():
                raise Cancelled("任务被取消")
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                break
            event = json.loads(data)
            if event.get("error"):
                raise LLMError("模型服务中止了生成")
            usage = event.get("usage") or usage
            for choice in event.get("choices") or []:
                delta = (choice.get("delta") or {}).get("content")
                if isinstance(delta, str):
                    content.append(delta)
                finish_reason = choice.get("finish_reason") or finish_reason
        if finish_reason != "stop":
            raise LLMError(f"模型未完整返回成品（{finish_reason or '流提前断开'}）")
        return {"choices": [{"message": {"content": "".join(content)}}], "usage": usage}

    # ------------------------------------------------------------ 各协议形状
    def _record_usage(self, data: dict) -> None:
        """记一次逻辑调用，并把各家不同的计费字段统一成 prompt/completion。

        chat / responses 用 prompt_tokens|input_tokens，Anthropic 用 input_tokens，
        Gemini 塞在 usageMetadata 里。以前只有 chat 记 token，换协议就统计成 0。
        """
        usage = data.get("usage") if isinstance(data, dict) else None
        if not isinstance(usage, dict):
            meta = data.get("usageMetadata") if isinstance(data, dict) else None
            usage = meta if isinstance(meta, dict) else None
        norm = None
        if isinstance(usage, dict):
            prompt = usage.get("prompt_tokens", usage.get("input_tokens",
                                                          usage.get("promptTokenCount")))
            completion = usage.get("completion_tokens", usage.get("output_tokens",
                                                                  usage.get("candidatesTokenCount")))
            if prompt is not None or completion is not None:
                norm = {"prompt_tokens": prompt or 0, "completion_tokens": completion or 0}
        self.usage.add(norm, 0.0)

    def _chat_anthropic(self, messages: list[dict], max_tokens: int,
                        temperature: float, cancelled=None) -> str:
        system = "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
        turns = [m for m in messages if m.get("role") != "system"]
        payload = {"model": self.cfg.model, "max_tokens": max_tokens,
                   "temperature": temperature, "messages": turns}
        if system:
            payload["system"] = system
        data = self._post("/v1/messages", payload, cancelled=cancelled)
        self._record_usage(data)
        blocks = data.get("content") or []
        text = "".join(str(b.get("text") or "") for b in blocks if isinstance(b, dict))
        if not text:
            raise LLMError(f"返回结构异常：{json.dumps(data, ensure_ascii=False)[:300]}")
        return text

    def _chat_responses(self, messages: list[dict], max_tokens: int,
                        temperature: float, cancelled=None) -> str:
        payload = {
            "model": self.cfg.model,
            "max_output_tokens": max_tokens,
            "temperature": temperature,
            "input": [{"role": m.get("role", "user"),
                       "content": [{"type": "input_text", "text": str(m.get("content") or "")}]}
                      for m in messages],
        }
        data = self._post("/v1/responses", payload, cancelled=cancelled)
        self._record_usage(data)
        if isinstance(data.get("output_text"), str) and data["output_text"].strip():
            return data["output_text"]
        chunks: list[str] = []
        for item in data.get("output") or []:
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") in ("output_text", "text"):
                    chunks.append(str(part.get("text") or ""))
        text = "".join(chunks)
        if not text:
            raise LLMError(f"返回结构异常：{json.dumps(data, ensure_ascii=False)[:300]}")
        return text

    def _chat_gemini(self, messages: list[dict], max_tokens: int,
                     temperature: float, cancelled=None) -> str:
        system = "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "system")
        contents = []
        for m in messages:
            if m.get("role") == "system":
                continue
            role = "model" if m.get("role") == "assistant" else "user"
            contents.append({"role": role, "parts": [{"text": str(m.get("content") or "")}]})
        payload: dict = {
            "contents": contents,
            "generationConfig": {"temperature": temperature, "maxOutputTokens": max_tokens},
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        path = f"/models/{self.cfg.model}:generateContent"
        data = self._request(self._join(path),
                             json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                             self._headers(), cancelled=cancelled)
        self._record_usage(data)
        parts: list[str] = []
        for cand in data.get("candidates") or []:
            for part in (cand.get("content") or {}).get("parts") or []:
                if isinstance(part, dict):
                    parts.append(str(part.get("text") or ""))
        text = "".join(parts)
        if not text:
            raise LLMError(f"返回结构异常：{json.dumps(data, ensure_ascii=False)[:300]}")
        return text
    def chat(
        self,
        messages: list[dict],
        *,
        json_mode: bool = False,
        max_tokens: int | None = None,
        temperature: float | None = None,
        cancelled=None,
    ) -> str:
        limit = max_tokens or self.cfg.max_tokens
        temp = self.cfg.temperature if temperature is None else temperature

        # 按 wire 分发：同一个 provider 可能是 chat / responses / anthropic / gemini
        if self.wire == "anthropic":
            return self._chat_anthropic(messages, limit, temp, cancelled=cancelled)
        if self.wire == "responses":
            return self._chat_responses(messages, limit, temp, cancelled=cancelled)
        if self.wire == "gemini":
            return self._chat_gemini(messages, limit, temp, cancelled=cancelled)

        stream = self.provider == "opencode-go"
        payload: dict = {
            "model": self.cfg.model,
            "messages": messages,
            "temperature": temp,
            "max_tokens": limit,
            "stream": stream,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        if stream and self.cfg.retries == 1 and self.cfg.model.startswith("deepseek-"):
            payload["reasoning_effort"] = "none"
        data = self._post("/chat/completions", payload, cancelled=cancelled, stream=stream)
        self._record_usage(data)
        try:
            content = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"返回结构异常：{json.dumps(data, ensure_ascii=False)[:300]}") from exc
        return content or ""

    def chat_json(self, messages: list[dict], *, cancelled=None, max_tokens: int | None = None,
                  repair: bool = True) -> dict:
        """要求 JSON；解析失败时让模型自己修一次。"""
        raw = self.chat(messages, json_mode=True, cancelled=cancelled, max_tokens=max_tokens)
        try:
            return json.loads(_strip_json(raw))
        except json.JSONDecodeError:
            if not repair:
                raise LLMError(f"模型没有返回合法 JSON：{raw[:200]}")
            fix = [
                {"role": "system", "content": "你只输出严格合法的 JSON，不要任何解释文字。"},
                {"role": "user", "content": f"下面这段不是合法 JSON，请修正后原样输出 JSON：\n{raw[:4000]}"},
            ]
            fixed = self.chat(fix, json_mode=True, temperature=0, cancelled=cancelled, max_tokens=max_tokens)
            try:
                return json.loads(_strip_json(fixed))
            except json.JSONDecodeError as exc:
                raise LLMError(f"两次都没拿到合法 JSON：{raw[:160]}") from exc

    # ------------------------------------------------------------ 诊断
    def list_models(self) -> list[str]:
        path = {"anthropic": "/v1/models", "gemini": "/models"}.get(self.wire, "/models")
        if self.wire == "responses":
            path = "/v1/models"
        url = self._join(path)
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        try:
            with urllib.request.urlopen(req, timeout=min(self.cfg.timeout, 20)) as res:
                data = json.loads(res.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            raise LLMError(f"列模型失败 HTTP {exc.code}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise LLMError(f"连不上 {url}：{exc}") from exc
        except json.JSONDecodeError as exc:
            raise LLMError(f"/models 返回不是 JSON：{exc}") from exc

        items = data.get("data") if isinstance(data, dict) else data
        if isinstance(data, dict) and isinstance(data.get("models"), list):
            items = data["models"]          # gemini 用 models[]，字段是 name="models/xxx"
        names: list[str] = []
        for item in items or []:
            if isinstance(item, dict):
                name = item.get("id") or item.get("name") or item.get("model")
                if name:
                    names.append(str(name).split("/")[-1])
            elif isinstance(item, str):
                names.append(item)
        return sorted(set(names))

    def test(self) -> dict:
        """连通性测试：列模型 + 一次极小的对话。"""
        started = time.time()
        result: dict = {"ok": False, "base": self.cfg.base_url, "model": self.cfg.model}
        try:
            models = self.list_models()
            result["models"] = models[:40]
            result["model_available"] = (not models) or self.cfg.model in models
        except LLMError as exc:
            result["models_error"] = str(exc)
            models = []

        try:
            reply = self.chat(
                [{"role": "user", "content": "只回复两个字：就绪"}],
                max_tokens=24, temperature=0,
            )
            result["ok"] = True
            result["reply"] = reply.strip()[:60]
        except (LLMError, Cancelled) as exc:
            result["error"] = str(exc)

        result["latency"] = round(time.time() - started, 2)
        result["usage"] = self.usage.to_dict()
        return result
