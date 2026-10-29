"""Cross-module value types. Frozen, strict, JSON-friendly."""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from app.core.enums import GateId, Severity
from app.core.ids import sha256_hex


class FrozenModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


_DIGITS = re.compile(r"\d+")


def make_fingerprint(gate: GateId, rule_id: str, file: str | None, message: str) -> str:
    """Stable finding fingerprint: volatile numbers in the message are collapsed to '#'."""
    normalized_file = (file or "").replace("\\", "/").lower()
    normalized_message = _DIGITS.sub("#", message.strip().lower())
    return sha256_hex(f"{gate.value}|{rule_id.lower()}|{normalized_file}|{normalized_message}")[:16]


class Finding(FrozenModel):
    gate: GateId
    severity: Severity
    rule_id: str = Field(min_length=1, max_length=200)
    file: str | None = None
    line: int | None = Field(default=None, ge=1)
    message: str = Field(min_length=1, max_length=4000)
    evidence: str = Field(default="", max_length=4000)
    fingerprint: str = Field(min_length=8, max_length=64)


class Section(FrozenModel):
    """One block of a compiled prompt. Lower `priority` number = more important (0 = invariants)."""

    name: str = Field(min_length=1, max_length=100)
    priority: int = Field(ge=0, le=100)
    text: str
    truncatable: bool = True


class ProbeResult(FrozenModel):
    name: str
    ok: bool
    detail: str
    version: str | None = None


class Handoff(FrozenModel):
    module: int = Field(ge=0)
    attempt: int = Field(ge=1, le=100)
    status: Literal["done", "blocked"]
    summary: str = Field(max_length=4000)
    files_changed: list[str] = Field(default_factory=list)
    commands_run: list[str] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    dependencies_added: list[str] = Field(default_factory=list)
