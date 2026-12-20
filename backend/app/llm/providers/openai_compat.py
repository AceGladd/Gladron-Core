"""OpenAI-compatible LLM provider adapter and endpoint validation."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Collection, Mapping
from typing import Final
from urllib.parse import urlsplit

import httpx

from app.core.errors import ValidationFailure
from app.llm.http import ProviderHttp
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMBadRequest,
    ModelInfo,
    PrivacyBlocked,
    ProviderClient,
    Usage,
)

PRESETS: Final[Mapping[str, str]] = {
    "openai": "https://api.openai.com/v1",
    "deepseek": "https://api.deepseek.com/v1",
    "zhipu": "https://open.bigmodel.cn/api/paas/v4",
    "xai": "https://api.x.ai/v1",
    "mistral": "https://api.mistral.ai/v1",
    "qwen": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
    "groq": "https://api.groq.com/openai/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "ollama": "http://localhost:11434/v1",
    "lmstudio": "http://localhost:1234/v1",
}

NON_CHAT_SUBSTRINGS: Final[tuple[str, ...]] = (
    "embed",
    "embedding",
    "tts",
    "whisper",
    "transcribe",
    "audio",
    "dall-e",
    "image",
    "moderation",
    "rerank",
    "search",
)


def is_chat_model_id(model_id: str) -> bool:
    """Return True if model_id does not contain any non-chat capability substring."""
    lower_id = model_id.lower()
    return not any(sub in lower_id for sub in NON_CHAT_SUBSTRINGS)

CANONICAL_LOOPBACK: Final[frozenset[str]] = frozenset({"localhost", "127.0.0.1", "::1"})


def validate_endpoint(
    url: str,
    *,
    confirmed_remote: bool,
    forbidden_ports: Collection[int] = (8420,),
) -> str:
    """Validate and normalize an LLM provider endpoint URL.

    Rules:
    - Scheme must be http or https (else ValidationFailure).
    - No credentials (user:pass@), no fragment, no query (else ValidationFailure).
    - Host must not be empty.
    - Canonical loopback hosts ('localhost', '127.0.0.1', '::1' only) allowed without remote confirmation.
    - Reject non-canonical loopback/hex/octal IPs (e.g. '0x7f.1', '127.0.0.2') with ValidationFailure.
    - Reject loopback ports in forbidden_ports (e.g. 8420) with ValidationFailure.
    - Any OTHER valid host requires confirmed_remote=True (else PrivacyBlocked).
    - http (non-TLS) for non-loopback host raises ValidationFailure("plain http only for loopback").
    - Link-local/metadata/zero/private-non-loopback addresses are ALWAYS rejected.
    - Returns URL without trailing slash.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValidationFailure("URL must be a non-empty string")

    clean_url = url.strip()
    parsed = urlsplit(clean_url)

    # 1. Scheme check
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValidationFailure(f"Scheme must be http or https, got {parsed.scheme!r}")

    # 2. Disallow credentials, query parameters, and fragments
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValidationFailure("URL must not contain credentials")

    if parsed.query:
        raise ValidationFailure("URL must not contain query parameters")

    if parsed.fragment:
        raise ValidationFailure("URL must not contain fragment")

    # 3. Host and port check
    hostname = parsed.hostname
    if not hostname:
        raise ValidationFailure("URL must have a non-empty host")

    hostname_lower = hostname.lower()

    try:
        port = parsed.port
    except ValueError as exc:
        raise ValidationFailure(f"Invalid port in URL: {exc}") from exc

    # 4. Cloud metadata hostnames
    if (
        hostname_lower in {"metadata.google.internal", "metadata", "instance-data"}
        or hostname_lower.endswith(".metadata.google.internal")
    ):
        raise ValidationFailure(f"Cloud metadata endpoint is forbidden: {hostname}")

    # 5. IP and loopback analysis
    is_canonical_loopback = hostname_lower in CANONICAL_LOOPBACK

    parsed_ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        parsed_ip = ipaddress.ip_address(hostname_lower)
    except ValueError:
        try:
            raw_v4 = socket.inet_aton(hostname_lower)
            parsed_ip = ipaddress.ip_address(socket.inet_ntoa(raw_v4))
        except (OSError, ValueError):
            parsed_ip = None

    if parsed_ip is not None:
        if parsed_ip.is_loopback and not is_canonical_loopback:
            raise ValidationFailure(f"Non-canonical loopback IP rejected: {hostname}")
        if parsed_ip.is_unspecified:
            raise ValidationFailure(f"Unspecified zero address rejected: {hostname}")
        if parsed_ip.is_link_local:
            raise ValidationFailure(f"Link-local address rejected: {hostname}")
        if parsed_ip.is_private and not is_canonical_loopback:
            raise ValidationFailure(f"Private non-loopback address rejected: {hostname}")
        if (parsed_ip.is_reserved and not is_canonical_loopback) or parsed_ip.is_multicast:
            raise ValidationFailure(f"Reserved or multicast address rejected: {hostname}")

    # 6. Loopback vs remote validation
    if is_canonical_loopback:
        if port is not None and port in forbidden_ports:
            raise ValidationFailure(f"Port {port} is forbidden on loopback")
    else:
        if scheme == "http":
            raise ValidationFailure("plain http only for loopback")
        if not confirmed_remote:
            raise PrivacyBlocked("remote endpoint requires explicit confirmation")

    return clean_url.rstrip("/")


class OpenAICompatProvider(ProviderClient):
    """Adapter for OpenAI-compatible LLM endpoints (cloud and local)."""

    def __init__(
        self,
        *,
        name: str,
        base_url: str,
        key_getter: Callable[[], str | None],
        keyless: bool = False,
        max_tokens_param: str = "max_tokens",
        confirmed_remote: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.name = name
        self.base_url = validate_endpoint(base_url, confirmed_remote=confirmed_remote)
        self.key_getter = key_getter
        self.keyless = keyless
        self.max_tokens_param = max_tokens_param
        self.confirmed_remote = confirmed_remote

        auth_header = "" if keyless else "Authorization"
        self._http = ProviderHttp(
            base_url=self.base_url,
            key_getter=key_getter,
            auth_header=auth_header,
            auth_prefix="Bearer ",
            transport=transport,
        )

    def __repr__(self) -> str:
        return (
            f"OpenAICompatProvider(name={self.name!r}, "
            f"base_url={self.base_url!r}, "
            f"keyless={self.keyless!r})"
        )

    async def list_models(self) -> list[ModelInfo]:
        """Fetch available chat/completion models from GET /models, deduplicated and sorted."""
        res = await self._http.request_json("GET", "/models")
        data_items = res.get("data")
        if not isinstance(data_items, list):
            data_items = res.get("models")
        if not isinstance(data_items, list):
            return []

        seen: dict[str, ModelInfo] = {}
        for item in data_items:
            if not isinstance(item, dict):
                continue
            mid = item.get("id")
            if isinstance(mid, str) and mid.strip():
                clean_id = mid.strip()
                if is_chat_model_id(clean_id) and clean_id not in seen:
                    seen[clean_id] = ModelInfo(id=clean_id, provider=self.name)
        return sorted(seen.values(), key=lambda m: m.id)

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Execute chat completion request via POST /chat/completions."""
        messages_payload: list[dict[str, str]] = [
            {"role": msg.role, "content": msg.content}
            for msg in request.messages
        ]

        payload: dict[str, object] = {
            "model": request.model,
            "messages": messages_payload,
            self.max_tokens_param: request.max_tokens,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.top_p is not None:
            payload["top_p"] = request.top_p
        if self.name == "ollama":
            payload["options"] = {"num_ctx": max(65_536, request.num_ctx or 65_536)}

        if request.json_schema is not None:
            payload["response_format"] = {"type": "json_object"}
            json_hint = "Respond with valid JSON only."
            has_system = False
            for m in messages_payload:
                if m["role"] == "system":
                    if json_hint not in m["content"]:
                        m["content"] = f"{m['content']}\n{json_hint}".strip()
                    has_system = True
                    break
            if not has_system:
                messages_payload.insert(0, {"role": "system", "content": json_hint})

        res = await self._http.request_json(
            "POST",
            "/chat/completions",
            json_body=payload,
            timeout_s=request.timeout_s,
        )

        choices = res.get("choices")
        if not isinstance(choices, list) or not choices:
            raise LLMBadRequest("response missing choices")

        first_choice = choices[0]
        if not isinstance(first_choice, dict):
            raise LLMBadRequest("malformed choice in response")

        message_obj = first_choice.get("message")
        if not isinstance(message_obj, dict):
            raise LLMBadRequest("malformed message in choice")

        content = message_obj.get("content")
        if content is None or not isinstance(content, str) or not content.strip():
            raise LLMBadRequest("empty completion")

        finish_reason = first_choice.get("finish_reason")
        raw_id = res.get("id")

        usage_dict = res.get("usage")
        tokens_in = 0
        tokens_cache_read = 0
        tokens_out = 0
        if isinstance(usage_dict, dict):
            prompt_total = max(0, int(usage_dict.get("prompt_tokens") or 0))
            cached = 0
            details = usage_dict.get("prompt_tokens_details")
            if isinstance(details, dict) and details.get("cached_tokens") is not None:
                cached = max(0, int(details.get("cached_tokens") or 0))
            elif usage_dict.get("cached_tokens") is not None:
                cached = max(0, int(usage_dict.get("cached_tokens") or 0))
            tokens_cache_read = min(prompt_total, cached)
            tokens_in = max(0, prompt_total - tokens_cache_read)
            tokens_out = max(0, int(usage_dict.get("completion_tokens") or 0))

        usage = Usage(
            tokens_in=tokens_in,
            tokens_cache_read=tokens_cache_read,
            tokens_out=tokens_out,
        )

        model_returned = res.get("model")
        model_str = str(model_returned) if model_returned is not None else request.model

        return CompletionResponse(
            text=content,
            usage=usage,
            model=model_str,
            provider=self.name,
            finish_reason=str(finish_reason) if finish_reason is not None else None,
            raw_id=str(raw_id) if raw_id is not None else None,
        )
