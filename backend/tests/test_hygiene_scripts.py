"""Tests for system hygiene, log budget, directory cleanup, project export, and scripts."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import uuid
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.enums import (
    AdrStatus,
    ArrStatus,
    GateId,
    GateStatus,
    ModuleKind,
    ModuleStatus,
    RunState,
)
from app.core.errors import PathEscapeError, ValidationFailure
from app.core.safe_exec import safe_run
from app.db.base import Base
from app.db.models_core import (
    Attempt,
    GateResult,
    Module,
    ModuleDependency,
    ModuleFile,
    Project,
)
from app.db.models_ext import (
    Adr,
    Arr,
    CodeMapState,
    ContractFreeze,
    Event,
    RuleProposal,
    StrategyOutcome,
)
from app.git.hooks import MANAGED_MARKER
from app.hygiene import (
    cleanup_stale_dirs,
    enforce_log_budget,
    export_project,
    main,
    remove_tree_with_retry,
    uninstall_hooks_everywhere,
    verify_export,
)

# --- 1. enforce_log_budget tests ---


def test_enforce_log_budget(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()

    # Create 8 log files of 100 bytes each with distinct mtimes
    files: list[Path] = []
    base_time = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC).timestamp()
    for i in range(8):
        f = logs_dir / f"app_{i:02d}.log"
        f.write_bytes(b"x" * 100)
        os.utime(f, (base_time + i * 10, base_time + i * 10))
        files.append(f)

    # Total size = 800 bytes. Budget = 350 bytes, keep_newest = 3.
    # Newest 3: files[5], files[6], files[7] MUST NOT be deleted.
    # Deletable: files[0..4].
    # To reach <= 350 bytes, we need to delete at least 5 files (800 - 500 = 300 <= 350).
    deleted = enforce_log_budget(logs_dir, max_total_bytes=350, keep_newest=3)

    assert len(deleted) == 5
    assert deleted == files[:5]

    for d in deleted:
        assert not d.exists()
    for kept in files[5:]:
        assert kept.exists()

    # Test path outside logs_dir refused
    outside = tmp_path / "other"
    outside.mkdir()
    with pytest.raises(PathEscapeError):
        enforce_log_budget(outside, max_total_bytes=100, allowed_root=logs_dir)


# --- 2. remove_tree_with_retry tests ---


def test_remove_tree_with_retry_readonly_and_retries(tmp_path: Path) -> None:
    target_dir = tmp_path / "target_to_remove"
    target_dir.mkdir()
    ro_file = target_dir / "readonly.txt"
    ro_file.write_text("protected", encoding="utf-8")
    ro_file.chmod(stat.S_IREAD)

    # Should successfully remove read-only file
    assert remove_tree_with_retry(target_dir, allowed_root=tmp_path) is True
    assert not target_dir.exists()

    # Retry simulation: succeeds on attempt 3
    retry_dir = tmp_path / "retry_dir"
    retry_dir.mkdir()
    call_counts = [0]
    orig_rmtree = shutil.rmtree

    def flaky_rmtree(path: Path | str, onerror: Any = None) -> None:
        call_counts[0] += 1
        if call_counts[0] < 3:
            raise PermissionError("Access is denied")
        orig_rmtree(path, onerror=onerror)

    from unittest.mock import patch

    sleep_calls: list[float] = []
    with patch("shutil.rmtree", side_effect=flaky_rmtree):
        success = remove_tree_with_retry(
            retry_dir,
            allowed_root=tmp_path,
            attempts=5,
            delay_s=0.01,
            sleep=sleep_calls.append,
        )
        assert success is True
        assert call_counts[0] == 3
        assert len(sleep_calls) == 2

    # Permanent failure returns False without raising
    fail_dir = tmp_path / "fail_dir"
    fail_dir.mkdir()
    with patch("shutil.rmtree", side_effect=PermissionError("Locked permanently")):
        failed = remove_tree_with_retry(
            fail_dir,
            allowed_root=tmp_path,
            attempts=2,
            delay_s=0.01,
            sleep=lambda _: None,
        )
        assert failed is False

    # Path outside allowed_root rejected
    outside = tmp_path.parent / "outside"
    with pytest.raises(PathEscapeError):
        remove_tree_with_retry(outside, allowed_root=tmp_path)


# --- 3. cleanup_stale_dirs tests ---


def test_cleanup_stale_dirs(tmp_path: Path) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()

    now = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    old_time = (now - timedelta(days=10)).timestamp()
    new_time = (now - timedelta(days=2)).timestamp()

    # Dir 1: old and not in use -> should be removed
    dir1 = scratch / "stale_dir"
    dir1.mkdir()
    f1 = dir1 / "file.txt"
    f1.write_text("old", encoding="utf-8")
    os.utime(f1, (old_time, old_time))
    os.utime(dir1, (old_time, old_time))

    # Dir 2: recent -> kept
    dir2 = scratch / "recent_dir"
    dir2.mkdir()
    f2 = dir2 / "file.txt"
    f2.write_text("recent", encoding="utf-8")
    os.utime(f2, (new_time, new_time))
    os.utime(dir2, (new_time, new_time))

    # Dir 3: old BUT in_use -> kept
    dir3 = scratch / "in_use_dir"
    dir3.mkdir()
    f3 = dir3 / "file.txt"
    f3.write_text("old_in_use", encoding="utf-8")
    os.utime(f3, (old_time, old_time))
    os.utime(dir3, (old_time, old_time))

    removed = cleanup_stale_dirs(scratch, older_than_days=5, in_use=[dir3], now=now)
    assert removed == [dir1]
    assert not dir1.exists()
    assert dir2.exists()
    assert dir3.exists()


# --- 4. export_project & verify_export tests ---


def test_export_project_and_verify(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)

    proj_id = uuid.uuid4().hex
    other_proj_id = uuid.uuid4().hex

    # Secret to be redacted
    fake_aws_key = "AKIAIOSFODNN7EXAMPLE"

    with session_factory() as session:
        p1 = Project(
            id=proj_id,
            run_state=RunState.IDLE,
            name=f"Proj {fake_aws_key}",
            target_repo_path=str(tmp_path / "repo1"),
        )
        p2 = Project(
            id=other_proj_id,
            run_state=RunState.IDLE,
            name="Other Proj",
            target_repo_path=str(tmp_path / "repo2"),
        )
        session.add_all([p1, p2])

        m1 = Module(
            id="m_01",
            project_id=proj_id,
            title="core",
            order_index=1,
            status=ModuleStatus.PASSED,
            kind=ModuleKind.FEATURE,
        )
        m_other = Module(
            id="m_02",
            project_id=other_proj_id,
            title="other_mod",
            order_index=2,
            status=ModuleStatus.READY,
            kind=ModuleKind.FEATURE,
        )
        session.add_all([m1, m_other])

        dep = ModuleDependency(module_id="m_01", depends_on_module_id="m_01_dep")
        mf = ModuleFile(module_id="m_01", path="src/main.py")
        session.add_all([dep, mf])

        att = Attempt(id="att_01", module_id="m_01", number=1, prompt_text="do work")
        session.add(att)

        gr = GateResult(
            id="gr_01",
            attempt_id="att_01",
            gate=GateId.P0,
            status=GateStatus.PASSED,
            findings_json=[],
        )
        session.add(gr)

        cf = ContractFreeze(
            id="cf_01",
            project_id=proj_id,
            contract_version=1,
            files_json={"spec": "abc"},
        )
        arr = Arr(
            id="arr_01",
            project_id=proj_id,
            title="arr",
            justification="just",
            proposed_diff="",
            status=ArrStatus.OPEN,
        )
        adr = Adr(
            id="adr_01",
            project_id=proj_id,
            adr_key="ADR-001",
            title="ADR Title",
            status=AdrStatus.ACCEPTED,
            body_markdown="ctx",
            enforce_json={},
        )
        rp = RuleProposal(
            id="rp_01",
            project_id=proj_id,
            text="rule",
            reason="rat",
            scope="all",
            source_event="ev",
        )
        so = StrategyOutcome(
            id="so_01",
            project_id=proj_id,
            attempt_number=1,
            template_version="v1",
            ladder_level=1,
            context_json={},
        )
        cms = CodeMapState(
            id="cms_01",
            project_id=proj_id,
            commit_sha="abc1234",
            provider="graphify",
            status="OK",
            stats_json={"nodes": 10},
        )
        ev = Event(
            project_id=proj_id,
            seq=1,
            type="project_created",
            payload_json={"info": fake_aws_key},
            hash="h" * 64,
            prev_hash="0" * 64,
        )
        session.add_all([cf, arr, adr, rp, so, cms, ev])
        session.commit()

    brain_dir = tmp_path / "brain"
    brain_dir.mkdir()
    (brain_dir / "Core.md").write_text(f"# Core invariants\nKey: {fake_aws_key}\n", encoding="utf-8")
    # Lock file and tmp file that must NOT be exported
    (brain_dir / ".locks").write_text("lock", encoding="utf-8")
    (brain_dir / "temp.tmp").write_text("temp", encoding="utf-8")

    events_jsonl = tmp_path / "events.jsonl"
    events_jsonl.write_text(f'{{"event": "start", "secret": "{fake_aws_key}"}}\n', encoding="utf-8")

    out_zip = tmp_path / "export" / "proj_export.zip"

    # Export project
    report = export_project(
        session_factory,
        project_id=proj_id,
        brain_dir=brain_dir,
        events_jsonl=events_jsonl,
        out_zip=out_zip,
    )

    assert out_zip.is_file()
    assert report.entries > 5
    assert report.bytes == out_zip.stat().st_size

    # Verify export returns []
    problems = verify_export(out_zip)
    assert problems == []

    # Inspect contents
    with zipfile.ZipFile(out_zip, "r") as zf:
        namelist = zf.namelist()
        assert "manifest.json" in namelist
        assert "db/projects.json" in namelist
        assert "db/modules.json" in namelist
        assert f"events/{proj_id}.jsonl" in namelist
        assert "brain/Core.md" in namelist

        # Excluded files
        assert "brain/.locks" not in namelist
        assert "brain/temp.tmp" not in namelist

        # Ensure fake AWS key was redacted
        core_md_text = zf.read("brain/Core.md").decode("utf-8")
        assert fake_aws_key not in core_md_text
        assert "[REDACTED" in core_md_text

        events_text = zf.read(f"events/{proj_id}.jsonl").decode("utf-8")
        assert fake_aws_key not in events_text

        projects_json = zf.read("db/projects.json").decode("utf-8")
        assert fake_aws_key not in projects_json

        # Ensure other project rows are absent
        assert other_proj_id not in projects_json
        modules_json = zf.read("db/modules.json").decode("utf-8")
        assert "m_02" not in modules_json

    # Test refusing out_zip inside brain_dir
    inside_zip = brain_dir / "inside.zip"
    with pytest.raises(ValidationFailure, match="Output archive cannot be inside brain directory"):
        export_project(
            session_factory,
            project_id=proj_id,
            brain_dir=brain_dir,
            events_jsonl=None,
            out_zip=inside_zip,
        )


def test_verify_export_detects_violations(tmp_path: Path) -> None:
    bad_zip = tmp_path / "tampered.zip"

    # 1. Tampered entry content
    manifest = {
        "project_id": "test",
        "created_at": datetime.now(UTC).isoformat(),
        "entries": {
            "file.txt": {
                "bytes": 4,
                "sha256": hashlib.sha256(b"true").hexdigest(),
            }
        },
    }
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("file.txt", b"fake")  # mismatch!

    issues = verify_export(bad_zip)
    assert any("mismatch" in issue for issue in issues)

    # 2. Forbidden file pattern (.env)
    env_zip = tmp_path / "env.zip"
    with zipfile.ZipFile(env_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"entries": {".env": {"bytes": 0, "sha256": ""}}}))
        zf.writestr(".env", b"SECRET=1")
    assert any("Forbidden entry pattern" in i for i in verify_export(env_zip))

    # 3. Zip-slip entry
    slip_zip = tmp_path / "slip.zip"
    with zipfile.ZipFile(slip_zip, "w") as zf:
        zf.writestr("manifest.json", json.dumps({"entries": {}}))
        zf.writestr("../escape.txt", b"evil")
    assert any("Zip-slip entry path rejected" in i for i in verify_export(slip_zip))


# --- 5. uninstall_hooks_everywhere tests ---


def test_uninstall_hooks_everywhere(tmp_path: Path) -> None:
    # Good repo
    good_repo = tmp_path / "good"
    good_repo.mkdir()
    subprocess.run(["git", "init", str(good_repo)], capture_output=True, check=True)

    hooks_dir = good_repo / ".git" / "hooks"
    hook_file = hooks_dir / "post-commit"
    hook_file.write_text(f"{MANAGED_MARKER}\necho gladron\n", encoding="utf-8")

    backup_file = hooks_dir / "post-commit.gladron-backup"
    original_hook = "#!/bin/sh\necho original user hook\n"
    backup_file.write_text(original_hook, encoding="utf-8")

    # Broken repo
    broken_repo = tmp_path / "broken_repo_dir"

    results = uninstall_hooks_everywhere({"good_p": good_repo, "broken_p": broken_repo})

    assert "good_p" in results
    assert "broken_p" in results

    # Good repo had backup restored byte-for-byte
    assert hook_file.read_text(encoding="utf-8") == original_hook
    assert not backup_file.exists()

    # Broken repo reported error
    assert any("error" in msg for msg in results["broken_p"])


# --- 6. main() subcommands tests ---


def test_hygiene_main_subcommands(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    logs_dir = tmp_path / "logs"
    logs_dir.mkdir()
    (logs_dir / "a.log").write_bytes(b"hello")

    # logs subcommand
    code = main(["logs", "--dir", str(logs_dir), "--budget-bytes", "10000", "--keep", "1"])
    assert code == 0
    out = capsys.readouterr().out
    assert "deleted" in json.loads(out)

    # cleanup subcommand
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    code2 = main(["cleanup", "--days", "1", "--root", str(scratch)])
    assert code2 == 0
    out2 = capsys.readouterr().out
    assert "cleaned" in json.loads(out2)


# --- 7. PowerShell tests (windows_only) ---


@pytest.mark.windows_only
def test_powershell_scripts_parse_cleanly() -> None:
    repo_root = Path(__file__).resolve().parent.parent.parent
    scripts = sorted((repo_root / "scripts").glob("*.ps1"))
    assert scripts, "expected PowerShell scripts in scripts/"
    for ps_file in scripts:
        target_path = ps_file.as_posix()
        ps_code = (
            "$errors = $null; $tokens = $null;\n"
            f"[System.Management.Automation.Language.Parser]::ParseFile('{target_path}', "
            "[ref]$tokens, [ref]$errors) | Out-Null;\n"
            "if ($errors.Count -gt 0) { foreach ($e in $errors) { Write-Error $e }; exit 1 } "
            "else { exit 0 }"
        )
        res = safe_run(
            ["powershell", "-NoProfile", "-Command", ps_code],
            cwd=repo_root,
            timeout_s=60.0,
        )
        assert res.returncode == 0, f"Parse error in {ps_file}: {res.stderr}"


@pytest.mark.windows_only
def test_start_gladron_dry_run_output_and_safety(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent.parent
    start_script = repo_root / "scripts" / "start_gladron.ps1"

    cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(start_script),
        "-DryRun",
        "-SkipDoctor",
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0
    stdout = res.stdout

    # Assert 6 step lines printed
    for step in range(1, 7):
        assert f"[{step}/6]" in stdout

    # Detached pythonw launch with hidden window and health polling
    assert "pythonw.exe" in stdout
    assert "Start-Process" in stdout
    assert "-WindowStyle Hidden" in stdout
    assert "http://127.0.0.1:8420/api/health" in stdout
    assert "60 seconds" in stdout
    assert "--force-dark-mode" not in stdout
    assert "--app-id" not in stdout
    assert "token" not in stdout.lower()

    # Doctor transcript target is announced when diagnostics run
    doc_cmd = cmd[:-1]  # drop -SkipDoctor
    doc_res = subprocess.run(doc_cmd, capture_output=True, text=True, check=False)
    assert doc_res.returncode == 0
    assert "startup-doctor.txt" in doc_res.stdout

    # Foreground mode keeps the attached python.exe behavior
    fg_cmd = [*cmd, "-Foreground"]
    fg_res = subprocess.run(fg_cmd, capture_output=True, text=True, check=False)
    assert fg_res.returncode == 0
    assert "Foreground mode" in fg_res.stdout
    assert "python.exe" in fg_res.stdout
    assert "Start-Process" not in fg_res.stdout


@pytest.mark.windows_only
def test_install_shortcut_whatif_and_repo_guard(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent.parent
    shortcut_script = repo_root / "scripts" / "install_shortcut.ps1"

    res = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(shortcut_script),
            "-WhatIf",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stderr
    out = res.stdout
    assert "Gladron Core.lnk" in out
    assert "pythonw.exe" in out
    assert "-m app.launcher" in out
    assert "gladron.ico" in out
    assert "Desktop" in out or "Desktop.lnk" in out
    assert "Start Menu" in out
    assert "token" not in out.lower()

    uninstall_res = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(shortcut_script),
            "-Uninstall",
            "-WhatIf",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert uninstall_res.returncode == 0, uninstall_res.stderr
    assert "Would remove" in uninstall_res.stdout
    assert "Gladron Core.lnk" in uninstall_res.stdout

    # Refuses to run outside the repository.
    outside = tmp_path / "scripts"
    outside.mkdir()
    copied = outside / "install_shortcut.ps1"
    copied.write_bytes(shortcut_script.read_bytes())
    outside_res = subprocess.run(
        [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(copied),
            "-WhatIf",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert outside_res.returncode != 0
    assert "inside the Gladron Core repository" in (outside_res.stderr + outside_res.stdout)


@pytest.mark.windows_only
def test_uninstall_powershell_safety_and_whatif(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parent.parent.parent
    uninstall_script = repo_root / "scripts" / "uninstall.ps1"

    fake_data = tmp_path / "Gladron"
    fake_tools = fake_data / "tools"
    fake_tools.mkdir(parents=True)
    (fake_tools / "tool.exe").write_bytes(b"bin")

    # 1. -WhatIf leaves directory intact
    whatif_cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(uninstall_script),
        "-DataDir",
        str(fake_data),
        "-WhatIf",
    ]
    res = subprocess.run(whatif_cmd, capture_output=True, text=True, check=False)
    assert res.returncode == 0
    assert fake_data.is_dir()
    assert fake_tools.is_dir()

    # 2. Refuses C:\ or path not ending in Gladron
    bad_cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(uninstall_script),
        "-DataDir",
        "C:\\",
        "-ConfirmText",
        "DELETE",
        "-Force",
    ]
    res_bad = subprocess.run(bad_cmd, capture_output=True, text=True, check=False)
    assert res_bad.returncode != 0

    not_gladron_cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(uninstall_script),
        "-DataDir",
        str(tmp_path / "other"),
        "-ConfirmText",
        "DELETE",
        "-Force",
    ]
    res_not = subprocess.run(not_gladron_cmd, capture_output=True, text=True, check=False)
    assert res_not.returncode != 0

    # 3. Valid removal with -ConfirmText DELETE -Force
    del_cmd = [
        "powershell",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(uninstall_script),
        "-DataDir",
        str(fake_data),
        "-ConfirmText",
        "DELETE",
        "-Force",
    ]
    res_del = subprocess.run(del_cmd, capture_output=True, text=True, check=False)
    assert res_del.returncode == 0
    assert not fake_data.exists()


def test_start_gladron_bat_keeps_window_open_on_failure() -> None:
    repo_root = Path(__file__).resolve().parent.parent.parent
    bat_file = repo_root / "scripts" / "start_gladron.bat"
    assert bat_file.is_file()
    raw = bat_file.read_bytes()
    assert b"\r\n" in raw
    text = raw.decode("utf-8")
    assert 'powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start_gladron.ps1" %*' in text
    assert "if not \"%GLADRON_EXIT%\"==\"0\"" in text
    assert "%CMDCMDLINE%" in text
    assert "pause" in text
    assert "exit /b %GLADRON_EXIT%" in text
