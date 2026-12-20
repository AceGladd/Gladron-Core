"""Data types, completion models, error hierarchy, and provider client protocol for LLM integration."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Final, Literal, Protocol

from pydantic import Field, field_validator

from app.core.errors import GladronError
from app.core.types import FrozenModel

Role = Literal["system", "user", "assistant"]


class LLMMessage(FrozenModel):
    """Single conversational turn or prompt instruction."""

    role: Role
    content: str = Field(min_length=1)
    cache_control: Literal["ephemeral"] | None = None

    @field_validator("content")
    @classmethod
    def validate_content_non_empty(cls, v: str) -> str:
        """Reject empty or whitespace-only message content."""
        if not v or not v.strip():
            raise ValueError("content must not be empty or whitespace only")
        return v


Purpose = Literal[
    "chat",
    "decompose",
    "inception",
    "diagnose",
    "audit",
    "red_team",
    "research",
    "preflight",
    "summarize",
]

PURPOSES: Final[tuple[str, ...]] = (
    "chat",
    "decompose",
    "inception",
    "diagnose",
    "audit",
    "red_team",
    "research",
    "preflight",
    "summarize",
)


class ModelInfo(FrozenModel):
    """Metadata describing a supported LLM model, its context limits, and pricing."""

    id: str
    provider: str
    context_window: int | None = None
    max_output_tokens: int | None = None
    input_price_per_mtok: float | None = None
    output_price_per_mtok: float | None = None
    cache_read_price_per_mtok: float | None = None
    cache_write_price_per_mtok: float | None = None
    zdr_supported: bool = False
    retention_warning: str | None = None
    price_cliff_tokens: int | None = None
    price_cliff_multiplier: float | None = None
    strip_sampling_params: bool = False
    default_num_ctx: int | None = None
    effort_tiers: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)


class CompletionRequest(FrozenModel):
    """Inference request parameters sent to an LLM provider."""

    model: str
    messages: list[LLMMessage]
    temperature: float | None = Field(default=0.2, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, ge=0.0, le=1.0)
    num_ctx: int | None = Field(default=None, ge=1024)
    effort: Literal["low", "medium", "high", "xhigh"] | None = None
    allow_price_cliff: bool = False
    max_tokens: int = Field(default=1000, ge=1, le=200000)
    json_schema: dict[str, object] | None = None
    timeout_s: float = Field(default=60.0, gt=0.0)
    cwd: Path | None = None
    execution_mode: Literal["plan", "accept-edits"] = "plan"
    cache_key: str | None = None
    gemini_cached_content: str | None = None
    conversation_id: str | None = None


class Usage(FrozenModel):
    """Cache-aware input and output token accounting for a completion invocation."""

    tokens_in: int = 0
    tokens_cache_read: int = 0
    tokens_cache_write: int = 0
    tokens_out: int = 0

    @property
    def total_tokens_in(self) -> int:
        """Total input tokens across uncached, cache-read, and cache-write buckets."""
        return self.tokens_in + self.tokens_cache_read + self.tokens_cache_write

    @property
    def cache_hit_ratio(self) -> float:
        """Fraction of input tokens served from provider prompt cache."""
        total = self.total_tokens_in
        if total <= 0:
            return 0.0
        return self.tokens_cache_read / total


class CompletionResponse(FrozenModel):
    """Standardized result returned by an LLM completion request."""

    text: str
    usage: Usage
    model: str
    provider: str
    finish_reason: str | None = None
    raw_id: str | None = None
    used_fallback: bool = False
    cache_savings_usd: float = 0.0


# ---------------------------------------------------------------------------
# Error hierarchy (all subclasses of GladronError)
# ---------------------------------------------------------------------------


class LLMRateLimited(GladronError):
    """Raised when an LLM provider throttles requests due to rate or concurrency limits."""

    code = "LLM_RATE_LIMITED"

    def __init__(
        self,
        message: str = "LLM rate limited",
        *,
        retry_after_s: float | None = None,
        details: Mapping[str, object] | None = None,
    ) -> None:
        super().__init__(message, details=details)
        self.retry_after_s = retry_after_s


class LLMQuotaExhausted(LLMRateLimited):
    """Raised when an LLM provider rejects requests due to quota, credit, or rate exhaustion."""

    code = "LLM_QUOTA_EXHAUSTED"


class LLMAuthError(GladronError):
    """Raised on missing, invalid, or expired API keys / credentials."""

    code = "LLM_AUTH"


class LLMTimeout(GladronError):
    """Raised when an LLM request exceeds the allotted timeout budget or HTTP 408 is returned."""

    code = "LLM_TIMEOUT"


class LLMProviderDown(GladronError):
    """Raised on 5xx server errors, network unreachable, or transport failures."""

    code = "LLM_PROVIDER_DOWN"


class LLMBadRequest(GladronError):
    """Raised on 4xx client errors, invalid parameters, schema mismatches, or unexpected redirects."""

    code = "LLM_BAD_REQUEST"


class BudgetExceeded(GladronError):
    """Raised when request cost or token count breaches project / module spending bounds."""

    code = "LLM_BUDGET_EXCEEDED"


class PrivacyBlocked(GladronError):
    """Raised when policy forbids sending data to an external provider."""

    code = "LLM_PRIVACY_BLOCKED"


# ---------------------------------------------------------------------------
# ProviderClient Protocol
# ---------------------------------------------------------------------------


class ProviderClient(Protocol):
    """Protocol for LLM provider adapters capable of listing models and executing completions."""

    name: str

    async def list_models(self) -> list[ModelInfo]:
        """List available models supported by this provider."""
        ...

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        """Execute a completion request against this provider."""
        ...


_FAMILY_PREFIX_MAP: Final[tuple[tuple[tuple[str, ...], str], ...]] = (
    (("claude",), "anthropic"),
    (("gemini", "gemma"), "gemini"),
    (("gpt", "o1", "o3", "o4"), "openai"),
    (("deepseek",), "deepseek"),
    (("qwen",), "qwen"),
    (("glm",), "zhipu"),
    (("mistral", "codestral", "devstral"), "mistral"),
    (("llama",), "meta"),
    (("grok",), "xai"),
)


def infer_model_family(provider_name: str, model_id: str) -> str:
    """Resolve canonical model family for cross-family red-team checks."""
    prov = provider_name.strip().lower()
    if not prov or prov.endswith("_cli") or prov in {"openrouter", "together", "groq", "ollama"}:
        clean = model_id.strip().lower()
        if "/" in clean:
            clean = clean.rsplit("/", 1)[-1].strip()
        if ":" in clean:
            clean = clean.split(":", 1)[-1].strip()
        for prefixes, family in _FAMILY_PREFIX_MAP:
            if clean.startswith(prefixes):
                return family
        return clean.split("-", 1)[0] or prov or "unknown"
    return prov
