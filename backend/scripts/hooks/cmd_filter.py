"""Deterministic high-noise shell output compressor (stdlib + optional rtk fast-path) (V8-P4)."""

from __future__ import annotations

import re
import shutil
import subprocess  # nosec B404
import sys
from dataclasses import dataclass
from typing import Final

__all__ = [
    "CompressedOutput",
    "compress_command_output",
]

_ANSI_RE: Final[re.Pattern[str]] = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PYTEST_DOTS_RE: Final[re.Pattern[str]] = re.compile(r"^[.sFxE]+\s*(?:\[\s*\d+%\])?\s*$")
_LOCKFILE_NAMES: Final[tuple[str, ...]] = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "poetry.lock",
    ".min.js",
    ".min.css",
)
_SPINNER_RE: Final[re.Pattern[str]] = re.compile(r"^[\s|/\-\\⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]+$")


@dataclass(frozen=True, slots=True)
class CompressedOutput:
    """Result of compressing verbose developer tool output while preserving 100% of errors."""

    text: str
    raw_chars: int
    compressed_chars: int
    savings_pct: float
    exit_code: int


def _strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def _compress_pytest(lines: list[str]) -> list[str]:
    kept: list[str] = []
    in_failures = False
    for ln in lines:
        s = ln.strip()
        if not s:
            if in_failures and kept and kept[-1] != "":
                kept.append("")
            continue
        if s.startswith(("=== FAILURES ===", "=== ERRORS ===", "=== short test summary")):
            in_failures = True
            kept.append(ln)
            continue
        if _PYTEST_DOTS_RE.match(s):
            continue
        if s.startswith(
            ("platform ", "cachedir:", "rootdir:", "configfile:", "plugins:", "collecting", "collected ")
        ):
            continue
        if (
            in_failures
            or s.startswith(("FAILED ", "ERROR ", "E   ", "> "))
            or " passed" in s
            or " failed" in s
            or " error" in s
        ):
            kept.append(ln)
    return kept


def _compress_git_diff(lines: list[str]) -> list[str]:
    kept: list[str] = []
    skip_file = False
    skipped_count = 0
    current_hunk_lines = 0
    max_hunk_lines = 40

    def _flush_skipped() -> None:
        nonlocal skipped_count
        if skipped_count > 0:
            kept.append(f"[... {skipped_count} lines omitted ...]")
            skipped_count = 0

    for ln in lines:
        if ln.startswith("diff --git "):
            _flush_skipped()
            current_hunk_lines = 0
            low = ln.lower()
            skip_file = any(name in low for name in _LOCKFILE_NAMES)
            kept.append(ln)
            if skip_file:
                kept.append("[lockfile/minified diff collapsed]")
            continue
        if skip_file:
            skipped_count += 1
            continue
        if ln.startswith("@@ "):
            _flush_skipped()
            current_hunk_lines = 0
            kept.append(ln)
            continue
        current_hunk_lines += 1
        if current_hunk_lines <= max_hunk_lines:
            kept.append(ln)
        else:
            skipped_count += 1
    _flush_skipped()
    return kept


def _compress_diagnostics(lines: list[str]) -> list[str]:
    counts: dict[str, int] = {}
    order: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not s:
            continue
        key = " ".join(s.split())
        if key not in counts:
            counts[key] = 1
            order.append(ln.rstrip())
        else:
            counts[key] += 1

    out: list[str] = []
    for ln in order:
        key = " ".join(ln.strip().split())
        cnt = counts[key]
        out.append(f"{ln} (x{cnt})" if cnt > 1 else ln)
    return out


def _compress_js_test(lines: list[str]) -> list[str]:
    kept: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not s or _SPINNER_RE.match(s):
            continue
        if s.startswith(("✓ ", "✔ ", "PASS ", "RUN  v", "Start at ", "Duration ")):
            continue
        kept.append(ln.rstrip())
    return kept


def _compress_cargo(lines: list[str]) -> list[str]:
    """Strip Cargo compilation/passing noise while preserving 100% of errors, warnings & failures."""
    kept: list[str] = []
    in_failure_block = False
    for ln in lines:
        s = ln.strip()
        if not s or _SPINNER_RE.match(s):
            if in_failure_block and kept and kept[-1] != "":
                kept.append("")
            continue
        if s.startswith(("failures:", "thread '", "error[", "error:", "warning:", "panicked at")):
            in_failure_block = True
            kept.append(ln.rstrip())
            continue
        if s.startswith(
            (
                "Compiling ",
                "Downloading ",
                "Downloaded ",
                "Updating ",
                "Fresh ",
                "Checking ",
                "Blocking ",
            )
        ):
            continue
        if s.startswith("test ") and s.endswith(" ... ok"):
            continue
        if s.startswith(("running ", "test result:", "Finished ", "Doc-tests ")):
            in_failure_block = False
            kept.append(ln.rstrip())
            continue
        if in_failure_block or "FAILED" in s or s.startswith(("-->", "|", "=", "help:", "note:")):
            kept.append(ln.rstrip())
    return kept


def _compress_dotnet(lines: list[str]) -> list[str]:
    """Strip MSBuild/dotnet restore boilerplate while preserving 100% of errors, warnings & test summary."""
    kept: list[str] = []
    for ln in lines:
        s = ln.strip()
        if not s or _SPINNER_RE.match(s):
            continue
        if s.startswith(
            (
                "Determining projects to restore",
                "All projects are up-to-date for restore",
                "Restored ",
                "MSBuild version ",
                "  Passed ",
            )
        ):
            continue
        low = s.lower()
        if (
            "error " in low
            or ": error" in low
            or "warning " in low
            or ": warning" in low
            or "failed" in low
            or s.startswith(("Build ", "Passed!", "Failed!", "Total tests:", "Generating native code"))
        ):
            kept.append(ln.rstrip())
    return kept


def _compress_supabase_pgtap(lines: list[str]) -> list[str]:
    """Strip passing pgTAP/Supabase boilerplate while preserving all SQL/assertion failures."""
    kept: list[str] = []
    in_failure = False
    for ln in lines:
        s = ln.strip()
        if not s or _SPINNER_RE.match(s):
            continue
        if s.startswith(("ok ", "Applying migration", "Pulling ", "Downloading ", "Starting ")):
            in_failure = False
            continue
        low = s.lower()
        if s.startswith(("not ok ", "ERROR", "DETAIL", "HINT", "WARNING", "# Failed")) or any(
            tok in low for tok in ("error:", "failed", "exception", "denied", "violation")
        ):
            in_failure = True
            kept.append(ln.rstrip())
            continue
        if in_failure or s.startswith(("Files=", "Result:", "All tests successful", "Test Summary")):
            kept.append(ln.rstrip())
    return kept


def _compress_playwright(lines: list[str]) -> list[str]:
    """Strip passing Playwright specs while preserving failures, traces, and final counts."""
    kept: list[str] = []
    in_failure = False
    for ln in lines:
        s = ln.strip()
        if not s or _SPINNER_RE.match(s):
            if in_failure and kept and kept[-1] != "":
                kept.append("")
            continue
        if s.startswith(("ok ", "✓ ", "✔ ", "Running ", "Slow test file:")):
            continue
        low = s.lower()
        if (
            s.startswith(("Error:", "Timeout", "Expected", "Received", "Locator:", "Call log:", "at "))
            or ") " in s[:6]
            or "failed" in low
            or "flaky" in low
        ):
            in_failure = True
            kept.append(ln.rstrip())
            continue
        if in_failure or any(tok in low for tok in (" passed", " skipped", "did not run")):
            kept.append(ln.rstrip())
    return kept


def compress_command_output(
    cmd_name: str,
    stdout: str,
    stderr: str,
    exit_code: int = 0,
) -> CompressedOutput:
    """Deterministically compress noisy tool output while preserving 100% of error lines."""
    combined_raw = "\n".join(part for part in (stdout, stderr) if part).strip()
    raw_chars = len(combined_raw)
    if not combined_raw:
        return CompressedOutput(
            text="",
            raw_chars=0,
            compressed_chars=0,
            savings_pct=0.0,
            exit_code=exit_code,
        )

    cleaned = _strip_ansi(combined_raw)
    lines = cleaned.splitlines()
    low_cmd = cmd_name.strip().lower()

    if "pytest" in low_cmd:
        out_lines = _compress_pytest(lines)
    elif "cargo" in low_cmd or "rustc" in low_cmd:
        out_lines = _compress_cargo(lines)
    elif "dotnet" in low_cmd or "msbuild" in low_cmd:
        out_lines = _compress_dotnet(lines)
    elif "supabase" in low_cmd or "pgtap" in low_cmd:
        out_lines = _compress_supabase_pgtap(lines)
    elif "playwright" in low_cmd:
        out_lines = _compress_playwright(lines)
    elif "git" in low_cmd and ("diff" in low_cmd or "status" in low_cmd):
        out_lines = _compress_git_diff(lines)
    elif any(k in low_cmd for k in ("ruff", "mypy", "tsc", "eslint")):
        out_lines = _compress_diagnostics(lines)
    elif any(k in low_cmd for k in ("vitest", "jest", "npm", "pnpm")):
        out_lines = _compress_js_test(lines)
    else:
        out_lines = _compress_diagnostics(lines)

    out_text = "\n".join(out_lines).strip()
    if not out_text and lines:
        out_text = lines[-1].strip()
    comp_chars = len(out_text)
    savings = (
        round(((raw_chars - comp_chars) / raw_chars) * 100.0, 2)
        if raw_chars > 0 and raw_chars >= comp_chars
        else 0.0
    )
    return CompressedOutput(
        text=out_text,
        raw_chars=raw_chars,
        compressed_chars=comp_chars,
        savings_pct=savings,
        exit_code=exit_code,
    )


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if "--" in args:
        args = args[args.index("--") + 1 :]
    if not args:
        return 0

    rtk = shutil.which("rtk")
    run_args = [rtk, *args] if rtk else args
    proc = subprocess.run(  # noqa: S603  # nosec B603
        run_args,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    cmd_label = " ".join(args[:2])
    compressed = compress_command_output(cmd_label, proc.stdout, proc.stderr, proc.returncode)
    if compressed.text:
        sys.stdout.write(compressed.text + "\n")
        sys.stdout.flush()
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
