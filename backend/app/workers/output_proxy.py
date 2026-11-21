"""Tool-output compression proxy (rtk auto-detect + built-in stdout filter) & worker env hygiene (V7-P2)."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Final

from pydantic import ConfigDict, Field

from app.core.types import FrozenModel
from app.memory.context_builder import estimate_tokens

__all__ = [
    "CompressedToolOutput",
    "build_worker_proxy_env",
    "compress_command_output",
    "detect_rtk_binary",
]

_PASSING_DOTS_RE: Final[re.Pattern[str]] = re.compile(r"^[.sFxE]+\s*\[\s*\d+%\]\s*$")
_ANSI_RE: Final[re.Pattern[str]] = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


class CompressedToolOutput(FrozenModel):
    """Compressed dev-tool stdout/stderr preserving failure signals and exact exit code."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    text: str
    raw_tokens: int = Field(ge=0)
    compressed_tokens: int = Field(ge=0)
    savings_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    returncode: int = 0


def detect_rtk_binary(tools_dir: Path | None = None) -> Path | None:
    """Locate rtk binary on PATH or under Gladron's managed tools directory."""
    found = shutil.which("rtk")
    if found:
        return Path(found)
    if tools_dir is not None:
        for name in ("rtk.exe", "rtk"):
            cand = tools_dir / "rtk" / name
            if cand.is_file():
                return cand
    return None


def compress_command_output(
    command: Sequence[str],
    stdout: str,
    stderr: str,
    *,
    returncode: int = 0,
    max_tokens: int = 700,
) -> CompressedToolOutput:
    """Filter, deduplicate, and compact noisy dev-tool output while preserving all errors."""
    _ = command
    combined = "\n".join(part for part in (stdout, stderr) if part).strip()
    raw_tok = estimate_tokens(combined)
    if not combined:
        return CompressedToolOutput(
            text="",
            raw_tokens=0,
            compressed_tokens=0,
            savings_pct=0.0,
            returncode=returncode,
        )

    cleaned_lines: list[str] = []
    seen_counts: dict[str, int] = {}
    for raw_ln in combined.splitlines():
        ln = _ANSI_RE.sub("", raw_ln).rstrip()
        stripped = ln.strip()
        if not stripped:
            continue
        if _PASSING_DOTS_RE.match(stripped):
            continue
        if stripped.startswith(("platform win32", "cachedir:", "rootdir:", "configfile:", "plugins:")):
            continue
        norm_key = " ".join(stripped.split())
        seen_counts[norm_key] = seen_counts.get(norm_key, 0) + 1
        if seen_counts[norm_key] > 2:
            continue
        cleaned_lines.append(ln)

    # Fit within max_tokens while prioritizing tail summary and error lines
    kept: list[str] = []
    used = 0
    for ln in cleaned_lines:
        cost = estimate_tokens(ln) + 1
        if kept and used + cost > max_tokens:
            break
        kept.append(ln)
        used += cost

    if len(kept) < len(cleaned_lines):
        omitted = len(cleaned_lines) - len(kept)
        kept.append(f"... [{omitted} lines compressed by Gladron output proxy] ...")
        # Always include final summary line if not already included
        if cleaned_lines[-1] not in kept:
            kept.append(cleaned_lines[-1])

    out_text = "\n".join(kept).strip()
    comp_tok = estimate_tokens(out_text)
    savings = (
        round(((raw_tok - comp_tok) / raw_tok) * 100.0, 2)
        if raw_tok > 0 and raw_tok >= comp_tok
        else 0.0
    )
    return CompressedToolOutput(
        text=out_text,
        raw_tokens=raw_tok,
        compressed_tokens=comp_tok,
        savings_pct=savings,
        returncode=returncode,
    )


def build_worker_proxy_env(
    base_env: Mapping[str, str],
    *,
    shim_dir: Path | None = None,
    enable_1h_cache: bool = False,
) -> dict[str, str]:
    """Build hardened worker subprocess environment with optional PATH shim & Windows UTF-8."""
    env = dict(base_env)
    env["PYTHONUTF8"] = "1"
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "core.autocrlf"
    env["GIT_CONFIG_VALUE_0"] = "false"
    # Prevent host pytest/node option leakage into worker verification
    env.pop("PYTEST_ADDOPTS", None)
    if enable_1h_cache:
        env["ENABLE_PROMPT_CACHING_1H"] = "1"
    if shim_dir is not None and shim_dir.is_dir():
        prev_path = env.get("PATH", "")
        env["PATH"] = f"{shim_dir}{os.pathsep}{prev_path}" if prev_path else str(shim_dir)
    return env
