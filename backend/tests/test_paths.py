"""Unit tests for safe path resolution within allowed root boundaries."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from app.core.config import (
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.errors import NotFoundError, PathEscapeError
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import get_redactor, high_entropy_tokens, shannon_entropy


def test_is_reserved_windows_name() -> None:
    assert is_reserved_windows_name("NUL")
    assert is_reserved_windows_name("nul.txt")
    assert is_reserved_windows_name("con.tar.gz")
    assert is_reserved_windows_name("prn   ")
    assert is_reserved_windows_name("aux.log")
    assert is_reserved_windows_name("com1")
    assert is_reserved_windows_name("lpt9")
    assert not is_reserved_windows_name("normal_file.txt")
    assert not is_reserved_windows_name("community")


def test_resolve_within_relative_inside(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)
    resolved = resolve_within("sub/file.txt", [root])
    assert resolved == (root / "sub" / "file.txt").resolve()


def test_resolve_within_absolute_inside(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)
    target = root / "sub" / "file.txt"
    resolved = resolve_within(target, [root])
    assert resolved == target.resolve()


def test_resolve_within_dot_dot_traversal_rejected(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)
    with pytest.raises(PathEscapeError) as exc_info:
        resolve_within("../outside.txt", [root])
    assert exc_info.value.details == {"path": "../outside.txt"}


def test_resolve_within_dot_dot_stays_inside_accepted(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)
    resolved = resolve_within("a/../b/file.txt", [root])
    assert resolved == (root / "b" / "file.txt").resolve()


@pytest.mark.windows_only
def test_resolve_within_different_case_accepted_on_windows(tmp_path: Path) -> None:
    root = tmp_path / "CaseSensitiveRoot"
    root.mkdir(parents=True, exist_ok=True)
    lower_str = str(root / "sub" / "file.txt").lower()
    resolved = resolve_within(lower_str, [root])
    assert str(resolved).lower() == lower_str.lower()


def test_resolve_within_unc_and_extended_paths_rejected(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(PathEscapeError):
        resolve_within(r"\\server\share\x", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("//server/share/x", [root])

    with pytest.raises(PathEscapeError):
        resolve_within(r"\\?\C:\x", [root])


def test_resolve_within_stream_syntax_rejected(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(PathEscapeError):
        resolve_within(r"C:\x:stream", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("file.txt:stream", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("c:stream", [root])


def test_resolve_within_reserved_names_rejected(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(PathEscapeError):
        resolve_within("sub/nul", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("sub/CON.txt", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("com1", [root])


def test_resolve_within_trailing_dot_or_space_rejected(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(PathEscapeError):
        resolve_within("sub/file. ", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("sub/file.", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("sub /file.txt", [root])


def test_resolve_within_empty_and_null_bytes_rejected(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)

    with pytest.raises(PathEscapeError):
        resolve_within("", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("   ", [root])

    with pytest.raises(PathEscapeError):
        resolve_within("file\x00.txt", [root])


def test_resolve_within_empty_roots_rejected() -> None:
    with pytest.raises(PathEscapeError) as exc_info:
        resolve_within("file.txt", [])
    assert exc_info.value.details == {"path": "file.txt"}


def test_resolve_within_sibling_prefix_attack_rejected(tmp_path: Path) -> None:
    proj_root = tmp_path / "proj"
    proj_root.mkdir(parents=True, exist_ok=True)
    evil_path = tmp_path / "proj-evil" / "x"
    evil_path.parent.mkdir(parents=True, exist_ok=True)

    with pytest.raises(PathEscapeError) as exc_info:
        resolve_within(evil_path, [proj_root])
    assert exc_info.value.details == {"path": str(evil_path)}


@pytest.mark.windows_only
def test_resolve_within_junction_escape_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir(parents=True, exist_ok=True)
    outside.mkdir(parents=True, exist_ok=True)
    secret_file = outside / "secret.txt"
    secret_file.write_text("outside data", encoding="utf-8")

    junction_link = root / "escape_link"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction_link), str(outside)],
        check=True,
        capture_output=True,
    )

    escape_target = junction_link / "secret.txt"
    with pytest.raises(PathEscapeError):
        resolve_within(escape_target, [root])


def test_resolve_within_must_exist_behavior(tmp_path: Path) -> None:
    root = tmp_path / "my_root"
    root.mkdir(parents=True, exist_ok=True)

    non_existent = root / "ghost.txt"
    # must_exist=False succeeds
    resolved = resolve_within(non_existent, [root], must_exist=False)
    assert resolved == non_existent.resolve()

    # must_exist=True raises NotFoundError
    with pytest.raises(NotFoundError):
        resolve_within(non_existent, [root], must_exist=True)

    # create file, must_exist=True succeeds
    non_existent.write_text("present", encoding="utf-8")
    resolved2 = resolve_within(non_existent, [root], must_exist=True)
    assert resolved2 == non_existent.resolve()


def test_resolve_within_error_details_has_path_not_root(tmp_path: Path) -> None:
    root = tmp_path / "confidential_root_path_never_leak"
    root.mkdir(parents=True, exist_ok=True)
    evil_path = tmp_path / "outside_escape" / "file.txt"

    with pytest.raises(PathEscapeError) as exc_info:
        resolve_within(evil_path, [root])

    details = exc_info.value.details
    assert "path" in details
    assert details["path"] == str(evil_path)
    # verify root string is never leaked into details
    assert not any("confidential_root_path_never_leak" in str(v) for v in details.values())
    assert not any("root" in k for k in details)


def test_resolve_within_integration_with_config_and_redactor(tmp_path: Path) -> None:
    dirs = ensure_data_dirs(tmp_path / "cfg_dirs")
    assert write_default_settings(dirs.settings_path) is True
    settings = load_settings(tmp_path / "cfg_dirs")
    rendered = render_settings_toml(settings)
    assert "api_port" in rendered

    # Test multi-root with a different drive to exercise ValueError handling
    dummy_drive = Path(r"Z:\other_drive_mount")
    resolved_db = resolve_within(dirs.db_path, [dummy_drive, dirs.root])
    assert resolved_db == dirs.db_path.resolve()

    repo_policy = Path(__file__).resolve().parents[2] / "policy.toml"
    policy = load_policy(repo_policy)
    assert policy.research.allowlist

    redactor = get_redactor()
    secret = "secret_path_segment_99"
    redactor.register(secret)
    redacted_text = redactor.redact(f"Accessing {resolved_db} with {secret}")
    assert "[REDACTED]" in redacted_text
    assert secret not in redacted_text

    obj_redacted = redactor.redact_obj(
        {"path": f"{resolved_db}_{secret}", "list": [secret], "tup": (secret, 1)}
    )
    assert isinstance(obj_redacted, dict)
    assert redactor.find_patterns("AWS AKIA1234567890ABCDEF")
    assert shannon_entropy("test_entropy") > 0.0
    assert high_entropy_tokens("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n")
