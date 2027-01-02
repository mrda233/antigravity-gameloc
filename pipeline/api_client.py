"""Zero-dependency OpenAI-compatible HTTP client for Mode B dual-model pipeline."""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple


TranslatorFn = Callable[[str, str], str]
ChatFn = Callable[[List[Dict[str, str]]], str]
DEFAULT_TIMEOUT_SEC = 120.0
DEFAULT_MAX_RETRIES = 3
VALID_REASONING_EFFORTS = ("", "none", "low", "medium", "high")

_LAST_CALL_USAGE_TLS = threading.local()


def extract_usage_from_response(data: Dict[str, Any]) -> Dict[str, int]:
    """
    Normalize token & KV-cache usage across OpenAI, DeepSeek, DeepInfra, and OpenRouter responses:
      - OpenAI / DeepInfra / OpenRouter: `usage.prompt_tokens_details.cached_tokens`
      - DeepSeek native: `usage.prompt_cache_hit_tokens`
      - Anthropic-style proxies: `usage.cache_read_input_tokens`
    """
    usage = data.get("usage") if isinstance(data, dict) else None
    if not isinstance(usage, dict):
        return {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    prompt_tok = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    comp_tok = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    total_tok = int(usage.get("total_tokens") or (prompt_tok + comp_tok))
    cached_tok = 0
    ptd = usage.get("prompt_tokens_details")
    if isinstance(ptd, dict) and ptd.get("cached_tokens") is not None:
        cached_tok = int(ptd.get("cached_tokens") or 0)
    elif usage.get("prompt_cache_hit_tokens") is not None:
        cached_tok = int(usage.get("prompt_cache_hit_tokens") or 0)
    elif usage.get("cache_read_input_tokens") is not None:
        cached_tok = int(usage.get("cache_read_input_tokens") or 0)
    return {
        "prompt_tokens": max(0, prompt_tok),
        "cached_tokens": max(0, cached_tok),
        "completion_tokens": max(0, comp_tok),
        "total_tokens": max(0, total_tok),
    }


def record_last_call_usage(usage: Optional[Dict[str, int]]) -> None:
    _LAST_CALL_USAGE_TLS.usage = dict(usage) if isinstance(usage, dict) else {}


def consume_last_call_usage() -> Dict[str, int]:
    """Pop and return the most recent API call's normalized usage on the current thread."""
    u = getattr(_LAST_CALL_USAGE_TLS, "usage", None)
    _LAST_CALL_USAGE_TLS.usage = {}
    if not isinstance(u, dict) or not u:
        return {"prompt_tokens": 0, "cached_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    return {
        "prompt_tokens": int(u.get("prompt_tokens") or 0),
        "cached_tokens": int(u.get("cached_tokens") or 0),
        "completion_tokens": int(u.get("completion_tokens") or 0),
        "total_tokens": int(u.get("total_tokens") or 0),
    }


def normalize_reasoning_effort(value: Any) -> str:
    s = str(value or "").strip().lower()
    return s if s in VALID_REASONING_EFFORTS else ""

_ANCHOR_LINE_RE = re.compile(r"^\s*\[#\d{4,}\]", re.M)
_REFUSAL_PATTERNS = (
    "抱歉，我无法",
    "抱歉,我无法",
    "很抱歉，我无法",
    "我无法协助",
    "我无法翻译",
    "我无法提供",
    "我无法处理",
    "我不能翻译",
    "我不能协助",
    "我不能生成",
    "不能处理此类",
    "无法生成包含",
    "成人内容",
    "露骨的性",
    "色情内容",
    "违反了安全",
    "违反安全政策",
    "内容安全政策",
    "作为ai",
    "作为人工智能",
    "i'm sorry, i cannot",
    "i'm sorry, i can't",
    "i apologize, but i cannot",
    "i cannot fulfill",
    "i can't fulfill",
    "i cannot assist",
    "i can't assist",
    "i cannot translate",
    "i can't translate",
    "i am unable to",
    "i'm unable to",
    "explicit sexual",
    "sexually explicit",
    "nsfw content",
    "content policy",
    "safety guidelines",
    "申し訳ありませんが",
    "翻訳することはできません",
    "お手伝いできません",
    "お答えできません",
)


@dataclass
class ApiConfig:
    profile_id: str = "default"
    name: str = "默认 API"
    base_url: str = ""
    api_key: str = ""
    model: str = ""
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    temperature: float = 0.2
    reasoning_effort: str = ""
    extra_body: Dict[str, Any] = field(default_factory=dict)
    max_retries: int = DEFAULT_MAX_RETRIES
    source: str = "unconfigured"

    @property
    def is_ready(self) -> bool:
        return bool(self.base_url.strip() and self.api_key.strip() and self.model.strip())

    def to_safe_dict(self) -> Dict[str, Any]:
        key = self.api_key.strip()
        masked = ""
        if key:
            masked = ("*" * len(key)) if len(key) <= 8 else f"{key[:4]}...{key[-4:]}"
        return {
            "id": self.profile_id,
            "name": self.name,
            "base_url": self.base_url,
            "model": self.model,
            "has_api_key": bool(key),
            "api_key_masked": masked,
            "timeout_sec": self.timeout_sec,
            "temperature": self.temperature,
            "reasoning_effort": normalize_reasoning_effort(self.reasoning_effort),
            "extra_body": dict(self.extra_body) if isinstance(self.extra_body, dict) else {},
            "max_retries": self.max_retries,
            "is_ready": self.is_ready,
            "source": self.source,
        }

    def to_storage_dict(self) -> Dict[str, Any]:
        return {
            "id": self.profile_id,
            "name": self.name.strip() or self.model.strip() or "未命名 API",
            "base_url": self.base_url.strip(),
            "api_key": self.api_key.strip(),
            "model": self.model.strip(),
            "timeout_sec": float(self.timeout_sec or DEFAULT_TIMEOUT_SEC),
            "temperature": float(self.temperature),
            "reasoning_effort": normalize_reasoning_effort(self.reasoning_effort),
            "extra_body": dict(self.extra_body) if isinstance(self.extra_body, dict) else {},
            "max_retries": int(self.max_retries),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any], source: str = "gameloc_config") -> "ApiConfig":
        return cls(
            profile_id=str(data.get("id") or data.get("profile_id") or "default").strip(),
            name=str(data.get("name") or data.get("model") or "未命名 API").strip(),
            base_url=str(data.get("base_url") or data.get("api_base") or "").strip(),
            api_key=str(data.get("api_key") or "").strip(),
            model=str(data.get("model") or "").strip(),
            timeout_sec=float(data.get("timeout_sec") or data.get("timeout") or DEFAULT_TIMEOUT_SEC),
            temperature=float(data.get("temperature") if data.get("temperature") is not None else 0.2),
            reasoning_effort=normalize_reasoning_effort(data.get("reasoning_effort")),
            extra_body=dict(data.get("extra_body")) if isinstance(data.get("extra_body"), dict) else {},
            max_retries=int(data.get("max_retries") if data.get("max_retries") is not None else DEFAULT_MAX_RETRIES),
            source=source,
        )


def _normalize_chat_endpoint(base_url: str) -> str:
    url = base_url.strip().rstrip("/")
    if not url:
        return ""
    if url.endswith("/chat/completions"):
        return url
    if re.search(r"/v\d+(?:beta)?$", url) or url.endswith("/openai"):
        return f"{url}/chat/completions"
    return f"{url}/v1/chat/completions"


def _read_json_safe(path: Path) -> Optional[Any]:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def load_api_config(config_path: Optional[Path] = None) -> ApiConfig:
    """
    Backward-compatible single-profile loader (used by CLI `pipeline` when no profile ID is given).
    Priority:
      1. Explicit config_path (single dict or multi-profile file)
      2. Environment variables (GAMELOC_API_BASE / GAMELOC_API_KEY / GAMELOC_API_MODEL)
    """
    if config_path is not None:
        raw = _read_json_safe(config_path)
        if isinstance(raw, dict):
            if isinstance(raw.get("profiles"), list) and raw["profiles"]:
                first = raw["profiles"][0]
                if isinstance(first, dict):
                    cfg = ApiConfig.from_dict(first, source="gameloc_config")
                    if cfg.is_ready:
                        return cfg
            else:
                cfg = ApiConfig.from_dict(raw, source="gameloc_config")
                if cfg.is_ready:
                    return cfg

    env_base = os.environ.get("GAMELOC_API_BASE", "").strip()
    env_key = os.environ.get("GAMELOC_API_KEY", "").strip()
    env_model = os.environ.get("GAMELOC_API_MODEL", "").strip()
    if env_base and env_key and env_model:
        return ApiConfig(
            profile_id="env",
            name=f"ENV ({env_model})",
            base_url=env_base,
            api_key=env_key,
            model=env_model,
            timeout_sec=DEFAULT_TIMEOUT_SEC,
            source="env",
        )

    return ApiConfig(source="unconfigured")


def save_api_config(config_path: Path, cfg: ApiConfig) -> Path:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = config_path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps(cfg.to_storage_dict(), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(tmp, config_path)
    return config_path


def is_likely_refusal(text: str) -> bool:
    """Detect whether an LLM response looks like a safety/content-policy refusal."""
    s = (text or "").strip()
    if not s:
        return False
    # If anchored translation lines are present, treat as normal output (validator handles partial issues)
    if _ANCHOR_LINE_RE.search(s):
        return False
    lowered = s.lower()
    return any(pat in lowered for pat in _REFUSAL_PATTERNS)


def call_openai_compatible_messages(
    cfg: ApiConfig,
    messages: List[Dict[str, str]],
    *,
    timeout_override: Optional[float] = None,
) -> str:
    """Execute a multi-turn chat completion call using Python stdlib urllib with 1s/2s/4s backoff."""
    if not cfg.is_ready:
        raise RuntimeError(f"外部翻译 API（{cfg.name}）尚未配置完整（需要 base_url、api_key、model）。")
    if not messages:
        raise ValueError("messages 不能为空。")

    endpoint = _normalize_chat_endpoint(cfg.base_url)
    payload: Dict[str, Any] = {
        "model": cfg.model,
        "temperature": cfg.temperature,
        "messages": messages,
    }
    re_val = normalize_reasoning_effort(cfg.reasoning_effort)
    if re_val in ("none", "low", "medium", "high"):
        if "openrouter.ai" in endpoint.lower():
            if re_val == "none":
                payload["reasoning"] = {"enabled": False}
            else:
                payload["reasoning"] = {"exclude": False, "effort": re_val}
        else:
            payload["reasoning_effort"] = re_val
    if isinstance(cfg.extra_body, dict):
        for k, v in cfg.extra_body.items():
            if k != "messages":
                payload[k] = v
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {cfg.api_key}",
    }

    eff_timeout = float(timeout_override or cfg.timeout_sec or DEFAULT_TIMEOUT_SEC)
    last_err: Optional[Exception] = None
    base_attempts = max(1, int(cfg.max_retries) + 1)
    max_rate_limit_attempts = max(base_attempts, 6)
    attempt = 0
    while attempt < max_rate_limit_attempts:
        req = urllib.request.Request(endpoint, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=eff_timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw_text)
            record_last_call_usage(extract_usage_from_response(data))
            choices = data.get("choices") or []
            if not choices:
                raise RuntimeError(f"API 返回无 choices：{raw_text[:200]}")
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if not isinstance(content, str) or not content.strip():
                raise RuntimeError("API 返回空内容。")
            return content
        except urllib.error.HTTPError as exc:
            err_detail = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace").strip()
                if raw_err:
                    err_detail = f" | {raw_err[:240]}"
            except Exception:
                pass
            last_err = RuntimeError(f"{exc}{err_detail}")
            is_rate_limit = exc.code in (429, 503, 529)
            limit = max_rate_limit_attempts if is_rate_limit else base_attempts
            attempt += 1
            if attempt < limit:
                if is_rate_limit:
                    retry_after_hdr = None
                    try:
                        retry_after_hdr = exc.headers.get("Retry-After") if exc.headers else None
                    except Exception:
                        retry_after_hdr = None
                    delay = 0.0
                    if retry_after_hdr:
                        try:
                            delay = max(0.5, min(30.0, float(retry_after_hdr)))
                        except ValueError:
                            delay = 0.0
                    if delay <= 0.0:
                        delay = min(16.0, float(2 << min(attempt - 1, 4))) + random.uniform(0.2, 1.0)
                    time.sleep(delay)
                else:
                    time.sleep(min(4.0, float(1 << min(attempt - 1, 3))) + random.uniform(0.05, 0.25))
                continue
            break
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_err = exc
            attempt += 1
            if attempt < base_attempts:
                time.sleep(min(4.0, float(1 << min(attempt - 1, 3))) + random.uniform(0.05, 0.25))
                continue
            break

    raise RuntimeError(f"外部 API 请求失败（已重试 {attempt} 次）：{last_err}")


def call_openai_compatible(
    cfg: ApiConfig,
    system_prompt: str,
    user_prompt: str,
    *,
    timeout_override: Optional[float] = None,
) -> str:
    """Execute a single-turn chat completion call using Python stdlib urllib."""
    return call_openai_compatible_messages(
        cfg,
        [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        timeout_override=timeout_override,
    )


def test_api_connection(cfg: ApiConfig, timeout_sec: float = 15.0) -> Tuple[bool, str, int]:
    """Run a lightweight 15s connectivity test against an OpenAI-compatible profile."""
    if not cfg.is_ready:
        return False, "配置不完整（缺少 base_url / api_key / model）", 0
    t0 = time.monotonic()
    test_cfg = ApiConfig(
        profile_id=cfg.profile_id,
        name=cfg.name,
        base_url=cfg.base_url,
        api_key=cfg.api_key,
        model=cfg.model,
        timeout_sec=timeout_sec,
        temperature=cfg.temperature,
        reasoning_effort=cfg.reasoning_effort,
        max_retries=0,
        source=cfg.source,
    )
    try:
        reply = call_openai_compatible(
            test_cfg,
            "You are a connectivity test.",
            "Reply with OK only.",
            timeout_override=timeout_sec,
        )
        ms = int((time.monotonic() - t0) * 1000)
        return True, f"连接成功 ({ms}ms)：{reply.strip()[:40]}", ms
    except Exception as exc:
        ms = int((time.monotonic() - t0) * 1000)
        return False, str(exc), ms


def make_api_translator(cfg: ApiConfig) -> TranslatorFn:
    """Wrap an ApiConfig into a TranslatorFn(system_prompt, user_prompt) -> str."""
    def _translate(system_prompt: str, user_prompt: str) -> str:
        return call_openai_compatible(cfg, system_prompt, user_prompt)
    return _translate


def make_api_chat_client(cfg: ApiConfig) -> ChatFn:
    """Wrap an ApiConfig into a multi-turn ChatFn(messages) -> str."""
    def _chat(messages: List[Dict[str, str]]) -> str:
        return call_openai_compatible_messages(cfg, messages)
    return _chat


def wrap_translator_as_chat_fn(translator_fn: TranslatorFn) -> ChatFn:
    """
    Adapt a legacy 2-arg TranslatorFn(sys, user) -> str into a multi-turn ChatFn(messages) -> str.
    If Layer 0 contains a Lead Pilot few-shot pair, folds it into the user prompt header so
    legacy single-turn translators still receive the exemplar without breaking anchor extraction.
    """
    def _chat(messages: List[Dict[str, str]]) -> str:
        sys_parts: List[str] = []
        last_user = ""
        pilot_exemplar = ""
        if (
            len(messages) >= 4
            and messages[1].get("role") == "user"
            and "领航标杆范例" in str(messages[1].get("content") or "")
            and messages[2].get("role") == "assistant"
        ):
            pilot_exemplar = str(messages[2].get("content") or "").strip()
        for msg in messages:
            role = msg.get("role")
            content = str(msg.get("content") or "")
            if role == "system":
                sys_parts.append(content)
            elif role == "user":
                last_user = content
        if pilot_exemplar and "领航模型标杆译文范例" not in last_user:
            last_user = (
                "【领航模型标杆译文范例（请严格对齐此文风、称谓与标点习惯）】\n"
                + pilot_exemplar
                + "\n\n"
                + last_user
            )
        return translator_fn("\n\n".join(sys_parts), last_user)
    return _chat
