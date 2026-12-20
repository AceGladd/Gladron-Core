"""Anthropic Claude API provider adapter and message formatting."""

from __future__ import annotations

from collections.abc import Callable
from typing import Final

import httpx

from app.core.errors import ValidationFailure
from app.llm.http import ProviderHttp
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMBadRequest,
    ModelInfo,
    ProviderClient,
    Usage,
)

DEFAULT_ANTHROPIC_BASE_URL: Final[str] = "https://api.anthropic.com/v1"
DEFAULT_ANTHROPIC_VERSION: Final[str] = "2023-06-01"
MAX_MODEL_PAGES: Final[int] = 5
MAX_CACHE_BREAKPOINTS: Final[int] = 4
JSON_HINT: Final[str] = "Respond with a single valid JSON value and nothing else."


def _select_cache_breakpoints(
    sys_marked: list[int],
    msg_marked: list[int],
    *,
    limit: int = MAX_CACHE_BREAKPOINTS,
) -> tuple[set[int], set[int]]:
    """Select at most `limit` cache breakpoints: prefer last system block + up to 3 latest messages."""
    if len(sys_marked) + len(msg_marked) <= limit:
        return set(sys_marked), set(msg_marked)

    chosen_sys: set[int] = set()
    chosen_msg: set[int] = set()
    remaining = limit

    if sys_marked and remaining > 0:
        chosen_sys.add(sys_marked[-1])
        remaining -= 1

    if msg_marked and remaining > 0:
        take_msgs = msg_marked[-remaining:]
        chosen_msg.update(take_msgs)
        remaining -= len(take_msgs)

    if remaining > 0 and len(sys_marked) > 1:
        extra_sys = sys_marked[:-1][-remaining:]
        chosen_sys.update(extra_sys)

    return chosen_sys, chosen_msg


class AnthropicProvider(ProviderClient):
    """Provider adapter for Anthropic Messages API."""

    name: str = "anthropic"

    def __init__(
        self,
        *,
        key_getter: Callable[[], str | None],
        base_url: str = DEFAULT_ANTHROPIC_BASE_URL,
        version: str = DEFAULT_ANTHROPIC_VERSION,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.version = version
        self.key_getter = key_getter
        self._http = ProviderHttp(
            base_url=self.base_url,
            key_getter=key_getter,
            auth_header="x-api-key",
            auth_prefix="",
            extra_headers={"anthropic-version": self.version},
            transport=transport,
        )

    def __repr__(self) -> str:
        return (
            f"AnthropicProvider(name={self.name!r}, "
            f"base_url={self.base_url!r}, "
            f"version={self.version!r})"
        )

    async def list_models(self) -> list[ModelInfo]:
        """Fetch models supporting Anthropic API via cursor pagination (max 5 pages)."""
        models: list[ModelInfo] = []
        next_after_id: str | None = None

        for _ in range(MAX_MODEL_PAGES):
            path = "/models"
            if next_after_id:
                path = f"/models?after_id={next_after_id}"

            res = await self._http.request_json("GET", path)
            data = res.get("data")
            if isinstance(data, list):
                for item in data:
                    if isinstance(item, dict):
                        mid = item.get("id")
                        if isinstance(mid, str) and mid.strip():
                            models.append(ModelInfo(id=mid.strip(), provider=self.name))

            has_more = res.get("has_more") is True
            last_id = res.get("last_id")
            if not has_more or not isinstance(last_id, str) or not last_id.strip():
                break

            next_after_id = last_id.strip()

        return models

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Execute completion request against POST /messages with prompt caching support."""
        # 1. System prompt extraction (preserve cache_control markers per fragment)
        sys_fragments: list[tuple[str, bool]] = [
            (m.content, m.cache_control == "ephemeral")
            for m in request.messages
            if m.role == "system"
        ]
        has_cached_system = any(cached for _, cached in sys_fragments)

        # 2. JSON hint appending (keep separate non-cached block if structured system is used)
        if request.json_schema is not None:
            combined_sys = "\n".join(text for text, _ in sys_fragments)
            if JSON_HINT not in combined_sys:
                sys_fragments.append((JSON_HINT, False))

        # 3. Conversational messages validation & merging (preserving cache_control markers)
        conversation_msgs = [m for m in request.messages if m.role != "system"]
        if not conversation_msgs:
            raise ValidationFailure("Conversation must have at least one non-system message")

        if conversation_msgs[0].role == "assistant":
            raise ValidationFailure("Conversation must start with a user turn, not assistant")

        merged_raw: list[tuple[str, str, bool]] = []
        for msg in conversation_msgs:
            role = msg.role
            is_cached = msg.cache_control == "ephemeral"
            if merged_raw and merged_raw[-1][0] == role:
                prev_role, prev_text, prev_cached = merged_raw[-1]
                merged_raw[-1] = (prev_role, f"{prev_text}\n{msg.content}", prev_cached or is_cached)
            else:
                merged_raw.append((role, msg.content, is_cached))

        # 4. Enforce Anthropic max-4 cache_control breakpoint limit
        sys_marked = [idx for idx, (_, cached) in enumerate(sys_fragments) if cached]
        msg_marked = [idx for idx, (_, _, cached) in enumerate(merged_raw) if cached]
        chosen_sys, chosen_msg = _select_cache_breakpoints(sys_marked, msg_marked)

        merged_msgs: list[dict[str, object]] = []
        for idx, (msg_role, text, _) in enumerate(merged_raw):
            if idx in chosen_msg:
                merged_msgs.append(
                    {
                        "role": msg_role,
                        "content": [
                            {
                                "type": "text",
                                "text": text,
                                "cache_control": {"type": "ephemeral"},
                            }
                        ],
                    }
                )
            else:
                merged_msgs.append({"role": msg_role, "content": text})

        # 5. Build payload
        payload: dict[str, object] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": merged_msgs,
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.top_p is not None:
            payload["top_p"] = request.top_p
        if sys_fragments:
            if has_cached_system:
                sys_blocks: list[dict[str, object]] = []
                for idx, (text, _) in enumerate(sys_fragments):
                    block: dict[str, object] = {"type": "text", "text": text}
                    if idx in chosen_sys:
                        block["cache_control"] = {"type": "ephemeral"}
                    sys_blocks.append(block)
                payload["system"] = sys_blocks
            else:
                payload["system"] = "\n".join(text for text, _ in sys_fragments)

        # 6. Execute request
        res = await self._http.request_json(
            "POST",
            "/messages",
            json_body=payload,
            timeout_s=request.timeout_s,
        )

        # 7. Parse response content blocks
        content_raw = res.get("content")
        if not isinstance(content_raw, list):
            raise LLMBadRequest("empty completion")

        text_blocks: list[str] = [
            block["text"]
            for block in content_raw
            if isinstance(block, dict)
            and block.get("type") == "text"
            and isinstance(block.get("text"), str)
        ]

        combined_text = "".join(text_blocks)
        if not combined_text.strip():
            raise LLMBadRequest("empty completion")

        stop_reason = res.get("stop_reason")
        finish_reason = str(stop_reason) if stop_reason is not None else None

        usage_dict = res.get("usage")
        tokens_in = 0
        tokens_cache_read = 0
        tokens_cache_write = 0
        tokens_out = 0
        if isinstance(usage_dict, dict):
            tokens_in = max(0, int(usage_dict.get("input_tokens") or 0))
            tokens_cache_read = max(0, int(usage_dict.get("cache_read_input_tokens") or 0))
            tokens_cache_write = max(0, int(usage_dict.get("cache_creation_input_tokens") or 0))
            tokens_out = max(0, int(usage_dict.get("output_tokens") or 0))

        usage = Usage(
            tokens_in=tokens_in,
            tokens_cache_read=tokens_cache_read,
            tokens_cache_write=tokens_cache_write,
            tokens_out=tokens_out,
        )
        raw_id = res.get("id")

        return CompletionResponse(
            text=combined_text,
            usage=usage,
            model=request.model,
            provider=self.name,
            finish_reason=finish_reason,
            raw_id=str(raw_id) if raw_id is not None else None,
        )
