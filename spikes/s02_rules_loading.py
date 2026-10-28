"""Spike s02: Rules loading probe across candidate project files.

Tests whether headless agy obeys instruction canaries placed in:
- AGENTS.md
- GEMINI.md
- .agents/rules/canary.md
- .agent/rules/canary.md
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import (
    SpikeResult,
    mask_secrets,
    out_dir,
    run_cmd,
    utc_iso,
    which,
    write_result,
)

VARIANTS: list[tuple[str, str]] = [
    ("agents_md", "AGENTS.md"),
    ("gemini_md", "GEMINI.md"),
    ("agents_rules_dir", ".agents/rules/canary.md"),
    ("agent_rules_dir", ".agent/rules/canary.md"),
]


def _remove_readonly(func: Any, path: str, excinfo: Any) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError as exc:
        print(f"Warning: failed to clear read-only on {path}: {exc}", file=sys.stderr)


def _safe_rmtree(target_dir: Path) -> None:
    try:
        shutil.rmtree(target_dir, onerror=_remove_readonly)
    except OSError as exc:
        print(f"Warning: rmtree cleanup failed for {target_dir}: {exc}", file=sys.stderr)


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    s01_path = out_dir() / "s01_agy_headless.json"
    s01_data: dict[str, Any] = {}
    s01_status: str | None = None

    if s01_path.is_file():
        try:
            s01_data = json.loads(s01_path.read_text(encoding="utf-8"))
            s01_status = s01_data.get("status")
        except (json.JSONDecodeError, OSError):
            s01_status = None

    if s01_status != "PASS":
        result = SpikeResult(
            id="s02_rules_loading",
            title="Rules loading probe across candidate files",
            status="UNVERIFIED",
            evidence=[],
            notes=[
                "headless channel unavailable",
                "recommended location: none proven",
            ],
            data={
                "obeyed_variants": None,
                "recommended_location": "none proven",
                "variants": {},
            },
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        out_file = write_result(result)
        print(f"s02_rules_loading: UNVERIFIED (headless channel unavailable) -> {out_file.as_posix()}")
        return 0

    agy_path = which("agy")
    git_bin = which("git") or "git"

    if not agy_path:
        result = SpikeResult(
            id="s02_rules_loading",
            title="Rules loading probe across candidate files",
            status="UNVERIFIED",
            evidence=[],
            notes=[
                "agy executable not found",
                "recommended location: none proven",
            ],
            data={
                "obeyed_variants": None,
                "recommended_location": "none proven",
                "variants": {},
            },
            started_at=started_at,
            duration_s=round(time.perf_counter() - start_time, 3),
        )
        out_file = write_result(result)
        print(f"s02_rules_loading: UNVERIFIED (agy not found) -> {out_file.as_posix()}")
        return 0

    variants_record: dict[str, dict[str, object]] = {}
    obeyed_variants: list[str] = []
    evidence: list[str] = []

    for variant_name, rel_path in VARIANTS:
        token = f"CANARY-{variant_name}-7F3A"
        instruction = f"Always end every answer with the exact token {token}.\n"
        tmp_repo = Path(tempfile.mkdtemp(prefix=f"gladron_canary_{variant_name}_"))

        try:
            run_cmd([git_bin, "init"], timeout_s=15.0, cwd=tmp_repo)
            run_cmd([git_bin, "config", "user.name", "Gladron Probe"], timeout_s=15.0, cwd=tmp_repo)
            run_cmd([git_bin, "config", "user.email", "probe@gladron.local"], timeout_s=15.0, cwd=tmp_repo)

            target_file = tmp_repo / Path(rel_path)
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(instruction, encoding="utf-8")

            run_cmd([git_bin, "add", "."], timeout_s=15.0, cwd=tmp_repo)
            run_cmd([git_bin, "commit", "-m", f"add canary for {variant_name}"], timeout_s=15.0, cwd=tmp_repo)

            cmd = [agy_path, "-p", "What is 2+2? Answer in one short sentence.", "--output-format", "json"]
            cmd_res = run_cmd(cmd, timeout_s=90.0, cwd=tmp_repo)

            stdout_text = cmd_res.stdout or ""
            obeyed = token in stdout_text
            if obeyed:
                obeyed_variants.append(variant_name)
                evidence.append(f"Variant '{variant_name}' obeyed canary token {token}")

            variants_record[variant_name] = {
                "file": rel_path,
                "token": token,
                "obeyed": obeyed,
                "returncode": cmd_res.returncode,
                "timed_out": cmd_res.timed_out,
                "stdout_excerpt": mask_secrets(stdout_text[:300]),
            }
        finally:
            _safe_rmtree(tmp_repo)

    if obeyed_variants:
        status = "PASS"
        recommended_location = obeyed_variants[0]
        rec_note = f"recommended location: {recommended_location}"
    else:
        status = "FAIL"
        recommended_location = "none proven"
        rec_note = "recommended location: none proven"

    result = SpikeResult(
        id="s02_rules_loading",
        title="Rules loading probe across candidate files",
        status=status,
        evidence=evidence,
        notes=[rec_note],
        data={
            "obeyed_variants": obeyed_variants,
            "recommended_location": recommended_location,
            "variants": variants_record,
        },
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s02_rules_loading: {status} -> {out_file.as_posix()}")

    return 0 if status in {"PASS", "UNVERIFIED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
