"""Core primitives, enumerations, identifiers, and configuration."""

from __future__ import annotations

from app.core.git_guard import assert_clean_staging, check_staged

__all__ = ["assert_clean_staging", "check_staged"]
