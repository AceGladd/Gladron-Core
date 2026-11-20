"""Adaptive surgical patcher with anchored SEARCH/REPLACE, AST guard, and atomic rollback."""

from __future__ import annotations

from app.patcher.adaptive import (
    FilePatch,
    PatchApplyError,
    PatchBatchResult,
    PatchMode,
    PatchStrategyPolicy,
    SearchReplaceHunk,
    SyntaxValidationError,
    apply_patch_text,
    apply_patches,
    parse_patch_blocks,
    select_patch_mode,
    validate_syntax,
)

__all__ = [
    "FilePatch",
    "PatchApplyError",
    "PatchBatchResult",
    "PatchMode",
    "PatchStrategyPolicy",
    "SearchReplaceHunk",
    "SyntaxValidationError",
    "apply_patch_text",
    "apply_patches",
    "parse_patch_blocks",
    "select_patch_mode",
    "validate_syntax",
]
