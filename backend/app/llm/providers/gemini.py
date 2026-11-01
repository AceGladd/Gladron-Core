"""Google Gemini API provider adapter and role mapping."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Final

import httpx

from app.llm.http import ProviderHttp
from app.llm.types import (
    CompletionRequest,
    CompletionResponse,
    LLMBadRequest,
    ModelInfo,
    ProviderClient,
    Usage,
)

MODEL_ID_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
DEFAULT_GEMINI_BASE_URL: Final[str] = "https://generativelanguage.googleapis.com/v1beta"

BLOCKED_FINISH_REASONS: Final[frozenset[str]] = frozenset({
    "SAFETY",
    "RECITATION",
    "BLOCKLIST",
    "PROHIBITED_CONTENT",
    "SPII",
})


class GeminiProvider(ProviderClient):
    """Provider adapter for Google Gemini API via direct REST endpoints."""

    name: str = "gemini"

    def __init__(
        self,
        *,
        key_getter: Callable[[], str | None],
        base_url: str = DEFAULT_GEMINI_BASE_URL,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.key_getter = key_getter
        self._http = ProviderHttp(
            base_url=self.base_url,
            key_getter=key_getter,
            auth_header="x-goog-api-key",
            auth_prefix="",
            transport=transport,
        )

    def __repr__(self) -> str:
        return f"GeminiProvider(name={self.name!r}, base_url={self.base_url!r})"

    async def list_models(self) -> list[ModelInfo]:
        """Fetch models supporting generateContent from GET /models."""
        res = await self._http.request_json("GET", "/models")
        models_raw = res.get("models")
        if not isinstance(models_raw, list):
            return []

        models: list[ModelInfo] = []
        for item in models_raw:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods")
            if not isinstance(methods, list) or "generateContent" not in methods:
                continue
            name_str = item.get("name")
            if not isinstance(name_str, str) or not name_str.strip():
                continue
            model_id = name_str.strip().removeprefix("models/")
            input_limit = item.get("inputTokenLimit")
            context_window = (
                int(input_limit) if isinstance(input_limit, (int, float)) else None
            )
            models.append(
                ModelInfo(
                    id=model_id,
                    provider=self.name,
                    context_window=context_window,
                )
            )
        return models

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Execute completion request against POST /models/<id>:generateContent."""
        # 1. Validate model ID before any request
        if not MODEL_ID_PATTERN.fullmatch(request.model):
            raise LLMBadRequest(f"Invalid model ID: {request.model!r}")

        # 2. Extract system instruction
        sys_msgs = [m.content for m in request.messages if m.role == "system"]
        system_instruction: dict[str, object] | None = None
        if sys_msgs:
            system_instruction = {"parts": [{"text": "\n".join(sys_msgs)}]}

        # 3. Map conversational turns (assistant -> model, merge consecutive same-role turns)
        contents: list[dict[str, object]] = []
        for msg in request.messages:
            if msg.role == "system":
                continue
            role = "model" if msg.role == "assistant" else "user"
            if contents and contents[-1]["role"] == role:
                prev_parts = contents[-1]["parts"]
                if (
                    isinstance(prev_parts, list)
                    and prev_parts
                    and isinstance(prev_parts[0], dict)
                ):
                    prev_text = prev_parts[0].get("text", "")
                    contents[-1]["parts"] = [{"text": f"{prev_text}\n{msg.content}"}]
                else:
                    contents[-1]["parts"] = [{"text": msg.content}]
            else:
                contents.append({"role": role, "parts": [{"text": msg.content}]})

        # 4. Build generationConfig
        generation_config: dict[str, object] = {
            "temperature": request.temperature,
            "maxOutputTokens": request.max_tokens,
        }
        if request.json_schema is not None:
            generation_config["responseMimeType"] = "application/json"

        # 5. Build request payload
        payload: dict[str, object] = {
            "contents": contents,
            "generationConfig": generation_config,
        }
        if system_instruction is not None:
            payload["systemInstruction"] = system_instruction

        path = f"/models/{request.model}:generateContent"
        res = await self._http.request_json(
            "POST",
            path,
            json_body=payload,
            timeout_s=request.timeout_s,
        )

        # 6. Parse candidates and response content
        candidates = res.get("candidates")
        if not isinstance(candidates, list) or not candidates:
            prompt_feedback = res.get("promptFeedback")
            block_reason = None
            if isinstance(prompt_feedback, dict):
                block_reason = prompt_feedback.get("blockReason")
            reason_str = str(block_reason) if block_reason else "NO_CANDIDATES"
            raise LLMBadRequest(f"blocked or empty completion: {reason_str}")

        first_candidate = candidates[0]
        if not isinstance(first_candidate, dict):
            raise LLMBadRequest("blocked or empty completion: MALFORMED_CANDIDATE")

        finish_reason = first_candidate.get("finishReason")
        finish_str = str(finish_reason) if finish_reason is not None else "UNKNOWN"

        if finish_str in BLOCKED_FINISH_REASONS:
            raise LLMBadRequest(f"blocked or empty completion: {finish_str}")

        content_obj = first_candidate.get("content")
        if not isinstance(content_obj, dict):
            raise LLMBadRequest(f"blocked or empty completion: {finish_str}")

        parts = content_obj.get("parts")
        if not isinstance(parts, list) or not parts:
            raise LLMBadRequest(f"blocked or empty completion: {finish_str}")

        text_parts = [
            part["text"]
            for part in parts
            if isinstance(part, dict) and isinstance(part.get("text"), str)
        ]

        combined_text = "".join(text_parts)
        if not combined_text.strip():
            raise LLMBadRequest(f"blocked or empty completion: {finish_str}")

        # 7. Token accounting
        usage_dict = res.get("usageMetadata")
        tokens_in = 0
        tokens_out = 0
        if isinstance(usage_dict, dict):
            tokens_in = int(usage_dict.get("promptTokenCount") or 0)
            tokens_out = int(usage_dict.get("candidatesTokenCount") or 0)

        usage = Usage(tokens_in=tokens_in, tokens_out=tokens_out)

        return CompletionResponse(
            text=combined_text,
            usage=usage,
            model=request.model,
            provider=self.name,
            finish_reason=str(finish_reason) if finish_reason is not None else None,
        )
