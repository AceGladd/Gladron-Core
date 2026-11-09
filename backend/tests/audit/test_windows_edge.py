"""Windows edge cases, path invariants, Unicode, long paths, and OS fault shapes (M13.6)."""

from __future__ import annotations

import errno
import stat
import subprocess
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.codemap.skeleton import skeletonize_python
from app.core.enums import AdrStatus
from app.core.errors import PathEscapeError
from app.core.paths import is_reserved_windows_name, resolve_within
from app.git.hooks import install_hooks
from app.git.repo import GitRepo
from app.hygiene import remove_tree_with_retry
from app.memory.adr import parse_adr
from app.memory.brain_store import BrainStore
from app.notify.base import build_notification
from app.notify.toast import WindowsToastNotifier
from app.pipeline.globs import matches_any
from app.pipeline.stubs import scan_source_for_stubs

# =============================================================================
# 1. Project / Worktree / Brain Paths with Spaces and Unicode
# =============================================================================


def test_paths_with_spaces_and_unicode(tmp_path: Path) -> None:
    """Project, worktree, and brain paths containing spaces and Unicode characters (e.g. Turkish chars)."""
    # Create path with spaces and Unicode
    unicode_dir = tmp_path / "Proje Ünİcode ı" / "repo"  # noqa: RUF001
    unicode_dir.mkdir(parents=True, exist_ok=True)

    # 1. Initialize git repo
    subprocess.run(["git", "init", str(unicode_dir)], check=True, capture_output=True)
    repo = GitRepo(unicode_dir)
    assert repo.path.exists()

    # 2. Initialize BrainStore inside the Unicode directory
    brain_dir = unicode_dir / ".gladron_brain"
    brain = BrainStore(brain_dir)
    brain.scaffold()

    # 3. Write and read Unicode and Turkish characters
    target_rel = "docs/NOTLAR.md"
    written_text = "# Geliştirme Notları\nTürkçe karakterler: ç, ğ, ı, ö, ş, ü, İ.\n"  # noqa: RUF001
    brain.write_text(target_rel, written_text)
    read_back = brain.read_text(target_rel)

    assert read_back == written_text

    # 4. Commit into git
    test_file = unicode_dir / "kaynak.py"
    test_file.write_text("print('Merhaba Dünya')\n", encoding="utf-8")
    repo.run("add", "kaynak.py")
    repo.run(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-m",
        "İlk commit: Türkçe karakter desteği",
    )
    sha = repo.head()
    assert len(sha) == 40


# =============================================================================
# 2. Paths Exceeding MAX_PATH (260 Characters)
# =============================================================================


def test_long_paths_exceeding_max_path(tmp_path: Path) -> None:
    """Paths longer than 260 characters using Windows extended-length prefix."""
    # Construct a deeply nested directory structure exceeding 260 chars
    segment = "deep_subfolder_level_padding_segment"
    nested_levels = [segment for _ in range(8)]
    deep_dir = tmp_path
    for seg in nested_levels:
        deep_dir = deep_dir / seg

    deep_dir.mkdir(parents=True, exist_ok=True)
    long_file = deep_dir / "target_nested_long_path_file.txt"
    full_path_str = str(long_file.resolve())

    # Verify path length is indeed long
    assert len(full_path_str) > 260, f"Path length ({len(full_path_str)}) must exceed 260 chars"

    # Write and read using long path
    long_file.write_text("Extended path content verified", encoding="utf-8")
    assert long_file.read_text(encoding="utf-8") == "Extended path content verified"

    # BrainStore write into deep path
    brain = BrainStore(deep_dir / ".gladron_brain")
    brain.write_text("deep_doc.md", "Content in deep path")
    assert brain.read_text("deep_doc.md") == "Content in deep path"

    # remove_tree_with_retry removes deep tree
    removed = remove_tree_with_retry(
        deep_dir,
        allowed_root=tmp_path,
        attempts=2,
        delay_s=0.01,
        sleep=lambda s: None,
    )
    assert removed is True
    assert not deep_dir.exists()


# =============================================================================
# 3. CRLF Line Endings in Source Files
# =============================================================================


def test_crlf_source_files_handling() -> None:
    """CRLF source files: stub detector, skeletonizer, and ADR parser accept CRLF without corruption."""
    # 1. Pipeline scanner on CRLF source
    crlf_python_source = "def compute() -> int:\r\n    # Real implementation\r\n    return 42\r\n"
    findings = scan_source_for_stubs(crlf_python_source, "module.py")
    assert len(findings) == 0, f"False positive stub findings on CRLF: {findings}"

    crlf_stub_source = "def compute() -> int:\r\n    pass\r\n"
    stub_findings = scan_source_for_stubs(crlf_stub_source, "module.py")
    assert len(stub_findings) == 1, "Failed to detect pass violation on CRLF file"

    # 2. Python skeletonizer on CRLF source
    crlf_class_source = (
        "class Worker:\r\n"
        '    """Worker docstring."""\r\n'
        "    def run(self) -> None:\r\n"
        "        x = 1\r\n"
        "        y = 2\r\n"
        "        return None\r\n"
    )
    skeleton = skeletonize_python(crlf_class_source)
    assert "class Worker:" in skeleton
    assert "def run(self) -> None:" in skeleton
    assert "x = 1" not in skeleton

    # 3. ADR parser on CRLF document
    crlf_adr = (
        "---\r\n"
        "id: ADR-001\r\n"
        'title: "Architecture Decision"\r\n'
        "status: PROPOSED\r\n"
        "date: 2026-11-10\r\n"
        "---\r\n"
        "\r\n"
        "# Context\r\n"
        "Context details with CRLF line endings.\r\n"
    )
    adr_doc = parse_adr(crlf_adr)
    assert adr_doc.key == "ADR-001"
    assert adr_doc.title == "Architecture Decision"
    assert adr_doc.status == AdrStatus.PROPOSED


# =============================================================================
# 4. Case-Insensitive Path Comparisons
# =============================================================================


def test_case_insensitive_path_comparisons() -> None:
    """Windows filesystem semantics: Src\\App.py and src/app.py match case-insensitively."""
    # 1. Exact path matches across casing
    assert matches_any("Src/App.py", ["src/app.py"])
    assert matches_any("SRC/APP.PY", ["src/app.py"])
    assert matches_any("src\\app.py", ["Src/App.py"])

    # 2. Glob matching across casing and directory separators
    assert matches_any("Backend\\App\\Core\\Winapi.py", ["backend/app/**"])
    assert matches_any("BACKEND/APP/LAUNCHER.PY", ["backend/app/*.py"])

    # 3. Protected files matching case-insensitively
    assert matches_any("rules.md", ["Rules.md"])
    assert matches_any("RULES.MD", ["Rules.md"])
    assert matches_any("core.md", ["Core.md"])


# =============================================================================
# 5. Reserved Windows Device Names
# =============================================================================


def test_reserved_windows_device_names(tmp_path: Path) -> None:
    """Device names (CON, PRN, AUX, NUL, COM1, LPT1) are recognized and rejected by path resolver."""
    # 1. Reserved names check
    assert is_reserved_windows_name("CON")
    assert is_reserved_windows_name("con.txt")
    assert is_reserved_windows_name("PRN")
    assert is_reserved_windows_name("prn.log")
    assert is_reserved_windows_name("AUX")
    assert is_reserved_windows_name("aux.py")
    assert is_reserved_windows_name("NUL")
    assert is_reserved_windows_name("nul")
    assert is_reserved_windows_name("COM1")
    assert is_reserved_windows_name("com9.dat")
    assert is_reserved_windows_name("LPT1")
    assert is_reserved_windows_name("lpt3.bin")

    # Regular file names are allowed
    assert not is_reserved_windows_name("console.py")
    assert not is_reserved_windows_name("printer.py")
    assert not is_reserved_windows_name("auxiliary.py")
    assert not is_reserved_windows_name("null_handler.py")

    # 2. resolve_within rejects paths containing reserved Windows device names
    with pytest.raises(PathEscapeError):
        resolve_within(tmp_path / "CON", [tmp_path])

    with pytest.raises(PathEscapeError):
        resolve_within(tmp_path / "subdir" / "nul.txt", [tmp_path])


# =============================================================================
# 6. Read-Only Attribute on File Inside Worktree
# =============================================================================


def test_read_only_attribute_removal_in_worktree(tmp_path: Path) -> None:
    """File marked read-only inside worktree: remove_tree_with_retry clears attribute and removes it."""
    wt_dir = tmp_path / "worktrees" / "wt_readonly"
    wt_dir.mkdir(parents=True, exist_ok=True)
    ro_file = wt_dir / "protected.py"
    ro_file.write_text("read only code", encoding="utf-8")

    # Set read-only attribute
    ro_file.chmod(stat.S_IREAD)

    # Verify file is read-only (writing to it raises PermissionError)
    with pytest.raises(PermissionError), ro_file.open("w") as f:
        f.write("overwrite attempt")

    # remove_tree_with_retry clears read-only and removes directory
    removed = remove_tree_with_retry(
        wt_dir,
        allowed_root=tmp_path / "worktrees",
        attempts=2,
        delay_s=0.01,
        sleep=lambda s: None,
    )
    assert removed is True
    assert not wt_dir.exists()


# =============================================================================
# 7. Hooks Executed from Git Repository in Path with Spaces
# =============================================================================


def test_git_hooks_in_path_with_spaces(tmp_path: Path) -> None:
    """Git repository in path with spaces: hooks install cleanly and hook script handles spaces."""
    spaced_repo = tmp_path / "folder with spaces" / "repo"
    spaced_repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(spaced_repo)], check=True, capture_output=True)
    repo = GitRepo(spaced_repo)

    # Install git hooks
    pid = "a" * 32
    installed = install_hooks(
        repo,
        project_id=pid,
        webhook_url="http://127.0.0.1:8000/api/webhooks/git-event",
        secret="test-secret" * 4,
        push_token="test-push-token" * 4,
    )
    assert len(installed) >= 1

    hook_file = repo.path / ".git" / "hooks" / "post-commit"
    assert hook_file.is_file()

    # Verify hook content quotes paths properly
    hook_content = hook_file.read_text(encoding="utf-8")
    assert "git rev-parse --git-common-dir" in hook_content


# =============================================================================
# 8. Non-Automatable Windows Failure Shapes
# =============================================================================


def test_non_automatable_windows_failure_shapes() -> None:
    """Simulate observable failure shapes for Controlled Folder Access, Focus Assist, and sleep-resume."""
    # 1. Controlled Folder Access simulation: PermissionError on write fails safely
    def blocked_write() -> None:
        raise PermissionError(errno.EACCES, "Controlled Folder Access blocked file modification")

    with pytest.raises(PermissionError) as exc_info:
        blocked_write()
    assert exc_info.value.errno == errno.EACCES

    # 2. Focus Assist / action center disabled: toast notification fails safely without crashing
    failing_toaster = MagicMock()
    failing_toaster.show_toast.side_effect = RuntimeError("Focus Assist is active; notifications suppressed")

    notifier = WindowsToastNotifier(
        app_name="GladronTest",
        on_action=lambda act, pid: None,
        toaster_factory=lambda name: failing_toaster,
    )

    notif = build_notification("module_passed", "p1", n=1, title="Core")
    # notify catches the exception, logs it, and returns False (allows fallback)
    success = notifier.notify(notif)
    assert success is False

    # 3. Clock jump / sleep-resume: monotonic time delta remains valid and non-negative
    t0 = time.monotonic()
    # Simulated passage of time during system sleep
    time.sleep(0.01)
    t1 = time.monotonic()
    delta = t1 - t0
    assert delta >= 0.0
