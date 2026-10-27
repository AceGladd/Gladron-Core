"""Tests for Gladron spike common utilities."""

from __future__ import annotations

import json
import re
import sys
import time
from pathlib import Path

import pytest

from spikes._common import (
    SpikeResult,
    kill_tree,
    mask_secrets,
    out_dir,
    package_version,
    run_cmd,
    spikes_dir,
    utc_iso,
    which,
    write_result,
)


def test_run_cmd_stdout() -> None:
    cmd = [sys.executable, "-c", "print('hi')"]
    out = run_cmd(cmd, timeout_s=5.0)
    assert out.returncode == 0
    assert out.stdout.strip() == "hi"
    assert out.stderr == ""
    assert out.timed_out is False
    assert out.duration_s >= 0.0


def test_run_cmd_timeout_handling() -> None:
    start = time.perf_counter()
    cmd = [sys.executable, "-c", "import time; time.sleep(30)"]
    out = run_cmd(cmd, timeout_s=1.0)
    elapsed = time.perf_counter() - start
    assert out.timed_out is True
    assert out.returncode is None
    assert elapsed < 10.0


def test_run_cmd_empty_args_raises() -> None:
    with pytest.raises(ValueError, match="empty"):
        run_cmd([], timeout_s=1.0)


def test_run_cmd_non_str_arg_raises() -> None:
    with pytest.raises(ValueError, match="Each arg must be str"):
        run_cmd([sys.executable, 123], timeout_s=1.0)  # type: ignore[list-item]


def test_run_cmd_non_zero_exit_does_not_raise() -> None:
    cmd = [sys.executable, "-c", "import sys; sys.exit(42)"]
    out = run_cmd(cmd, timeout_s=5.0)
    assert out.returncode == 42
    assert out.timed_out is False


def test_run_cmd_with_stdin() -> None:
    cmd = [sys.executable, "-c", "import sys; print(f'got:{sys.stdin.read()}')"]
    out = run_cmd(cmd, timeout_s=5.0, stdin_text="payload")
    assert out.returncode == 0
    assert out.stdout.strip() == "got:payload"


def test_spike_result_valid_statuses() -> None:
    for status in ("PASS", "FAIL", "UNVERIFIED"):
        res = SpikeResult(
            id="sp-valid",
            title="Valid Status",
            status=status,
            evidence=["ok"],
            notes=[],
            data={"k": "v"},
            started_at=utc_iso(),
            duration_s=0.1,
        )
        assert res.status == status


def test_spike_result_invalid_status_raises() -> None:
    with pytest.raises(ValueError, match="Invalid status"):
        SpikeResult(
            id="sp-invalid",
            title="Invalid",
            status="INVALID_STATUS",
            evidence=[],
            notes=[],
            data={},
            started_at=utc_iso(),
            duration_s=0.1,
        )


def test_write_result_masks_token_and_writes_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("spikes._common.out_dir", lambda: tmp_path)
    sample_ghp = "ghp_" + ("x" * 36)
    result = SpikeResult(
        id="sp-mask-check",
        title="Token Mask Verification",
        status="PASS",
        evidence=[f"Token was {sample_ghp}"],
        notes=[f"Logged: {sample_ghp}"],
        data={"credential": sample_ghp, "number": 42},
        started_at="2026-10-27T12:00:00Z",
        duration_s=0.75,
    )
    written_file = write_result(result)
    assert written_file == tmp_path / "sp-mask-check.json"
    assert written_file.is_file()

    raw_text = written_file.read_text(encoding="utf-8")
    assert sample_ghp not in raw_text
    assert "[REDACTED]" in raw_text

    loaded = json.loads(raw_text)
    assert loaded["id"] == "sp-mask-check"
    assert loaded["evidence"] == ["Token was [REDACTED]"]
    assert loaded["notes"] == ["Logged: [REDACTED]"]
    assert loaded["data"]["credential"] == "[REDACTED]"
    assert loaded["data"]["number"] == 42


def test_mask_secrets_bearer_and_patterns() -> None:
    assert mask_secrets("Bearer abc.def.ghi") == "[REDACTED]"
    assert mask_secrets("Authorization: Bearer my-token-123") == "Authorization: [REDACTED]"

    ghp_token = "ghp_" + ("k" * 36)
    assert mask_secrets(f"secret={ghp_token}") == "secret=[REDACTED]"

    sk_token = "sk-" + ("a" * 24)
    assert mask_secrets(f"api_key: {sk_token}") == "api_key: [REDACTED]"

    aiza_token = "AIza" + ("b" * 35)
    assert mask_secrets(f"google_key={aiza_token}") == "google_key=[REDACTED]"

    akia_token = "AKIA" + ("C" * 16)
    assert mask_secrets(f"aws_key={akia_token}") == "aws_key=[REDACTED]"


def test_utc_iso_format() -> None:
    stamp = utc_iso()
    assert stamp.endswith("Z")
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", stamp) is not None


def test_directories() -> None:
    s_dir = spikes_dir()
    assert s_dir.is_dir()
    o_dir = out_dir()
    assert o_dir.is_dir()
    assert o_dir.name == "out"


def test_which_lookup() -> None:
    assert which("python") is not None
    assert which("non_existent_binary_xyz_12345") is None


def test_package_version_lookup() -> None:
    assert package_version("pytest") is not None
    assert package_version("definitely_not_installed_package_xyz") is None


def test_kill_tree_non_existent_pid() -> None:
    kill_tree(99999999)
