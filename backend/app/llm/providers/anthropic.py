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
JSON_HINT: Final[str] = "Respond with a single valid JSON value and nothing else."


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
        """Execute completion request against POST /messages."""
        # 1. System prompt extraction
        sys_msgs = [m.content for m in request.messages if m.role == "system"]
        system_text: str | None = "\n".join(sys_msgs) if sys_msgs else None

        # 2. JSON hint appending
        if request.json_schema is not None:
            if system_text:
                if JSON_HINT not in system_text:
                    system_text = f"{system_text}\n{JSON_HINT}"
            else:
                system_text = JSON_HINT

        # 3. Conversational messages validation & merging
        conversation_msgs = [m for m in request.messages if m.role != "system"]
        if not conversation_msgs:
            raise ValidationFailure("Conversation must have at least one non-system message")

        if conversation_msgs[0].role == "assistant":
            raise ValidationFailure("Conversation must start with a user turn, not assistant")

        merged_msgs: list[dict[str, str]] = []
        for msg in conversation_msgs:
            role = msg.role
            if merged_msgs and merged_msgs[-1]["role"] == role:
                prev_text = merged_msgs[-1]["content"]
                merged_msgs[-1]["content"] = f"{prev_text}\n{msg.content}"
            else:
                merged_msgs.append({"role": role, "content": msg.content})

        # 4. Build payload
        payload: dict[str, object] = {
            "model": request.model,
            "max_tokens": request.max_tokens,
            "messages": merged_msgs,
            "temperature": request.temperature,
        }
        if system_text is not None:
            payload["system"] = system_text

        # 5. Execute request
        res = await self._http.request_json(
            "POST",
            "/messages",
            json_body=payload,
            timeout_s=request.timeout_s,
        )

        # 6. Parse response content blocks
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
        tokens_out = 0
        if isinstance(usage_dict, dict):
            tokens_in = int(usage_dict.get("input_tokens") or 0)
            tokens_out = int(usage_dict.get("output_tokens") or 0)

        usage = Usage(tokens_in=tokens_in, tokens_out=tokens_out)
        raw_id = res.get("id")

        return CompletionResponse(
            text=combined_text,
            usage=usage,
            model=request.model,
            provider=self.name,
            finish_reason=finish_reason,
            raw_id=str(raw_id) if raw_id is not None else None,
        )
