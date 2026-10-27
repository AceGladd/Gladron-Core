"""Common utilities and dataclasses for Gladron spike experiments."""

from __future__ import annotations

import importlib.metadata
import json
import re
import shutil
import subprocess
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import psutil

SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bBearer\s+\S+"),
    re.compile(r"\b(?:ghp_[A-Za-z0-9_]+|sk-[A-Za-z0-9_-]+|AIza[0-9A-Za-z-_]+|AKIA[0-9A-Z]+)\b"),
)


@dataclass
class CmdOutput:
    args: list[str]
    returncode: int | None
    stdout: str
    stderr: str
    timed_out: bool
    duration_s: float


@dataclass
class SpikeResult:
    id: str
    title: str
    status: str
    evidence: list[str]
    notes: list[str]
    data: dict[str, object]
    started_at: str
    duration_s: float

    def __post_init__(self) -> None:
        if self.status not in {"PASS", "FAIL", "UNVERIFIED"}:
            raise ValueError(f"Invalid status '{self.status}', must be PASS, FAIL, or UNVERIFIED")


def utc_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def spikes_dir() -> Path:
    return Path(__file__).resolve().parent


def out_dir() -> Path:
    out = spikes_dir() / "out"
    out.mkdir(parents=True, exist_ok=True)
    return out


def which(name: str) -> str | None:
    return shutil.which(name)


def kill_tree(pid: int) -> None:
    result = subprocess.run(
        ["taskkill", "/PID", str(pid), "/T", "/F"],
        capture_output=True,
        check=False,
        timeout=15,
        text=True,
    )
    if result.returncode != 0:
        if not psutil.pid_exists(pid):
            return
        raise RuntimeError(
            f"taskkill failed for PID {pid} (exit {result.returncode}): {result.stderr.strip()}"
        )


def run_cmd(
    args: Sequence[str],
    *,
    timeout_s: float,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    stdin_text: str | None = None,
) -> CmdOutput:
    if not args:
        raise ValueError("args must not be empty")
    for arg in args:
        if not isinstance(arg, str):
            raise ValueError(f"Each arg must be str, got {type(arg).__name__}")  # noqa: TRY004

    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    stdin_mode = subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL
    process_env = dict(env) if env is not None else None

    start = time.perf_counter()
    proc = subprocess.Popen(
        list(args),
        stdin=stdin_mode,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        cwd=cwd,
        env=process_env,
        encoding="utf-8",
        errors="replace",
        creationflags=creationflags,
    )

    try:
        stdout, stderr = proc.communicate(input=stdin_text, timeout=timeout_s)
        duration_s = time.perf_counter() - start
        return CmdOutput(
            args=list(args),
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
            duration_s=duration_s,
        )
    except subprocess.TimeoutExpired as exc:
        kill_tree(proc.pid)
        try:
            extra_stdout, extra_stderr = proc.communicate(timeout=5)
        except (subprocess.TimeoutExpired, subprocess.SubprocessError, OSError):
            extra_stdout = ""
            extra_stderr = ""
        duration_s = time.perf_counter() - start

        stdout = extra_stdout if extra_stdout else (exc.stdout if isinstance(exc.stdout, str) else "")
        stderr = extra_stderr if extra_stderr else (exc.stderr if isinstance(exc.stderr, str) else "")

        return CmdOutput(
            args=list(args),
            returncode=None,
            stdout=stdout or "",
            stderr=stderr or "",
            timed_out=True,
            duration_s=duration_s,
        )


def mask_secrets(text: str) -> str:
    masked = text
    for pattern in SECRET_PATTERNS:
        masked = pattern.sub("[REDACTED]", masked)
    return masked


def _mask_nested(obj: object) -> object:
    if isinstance(obj, str):
        return mask_secrets(obj)
    if isinstance(obj, dict):
        return {k: _mask_nested(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_mask_nested(v) for v in obj]
    return obj


def write_result(result: SpikeResult) -> Path:
    raw_dict = asdict(result)
    masked_dict = _mask_nested(raw_dict)
    target_path = out_dir() / f"{result.id}.json"
    content = json.dumps(masked_dict, indent=2, ensure_ascii=False) + "\n"
    target_path.write_text(content, encoding="utf-8")
    return target_path


def package_version(dist: str) -> str | None:
    try:
        return importlib.metadata.version(dist)
    except importlib.metadata.PackageNotFoundError:
        return None
