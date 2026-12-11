"""Tests for configuration, settings, and policy loader."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from app.core.config import (
    DEFAULT_ALLOWED_LICENSES,
    DEFAULT_COMPLETION_SIGNALS,
    DEFAULT_NOTIFY,
    DEFAULT_PROTECTED_PATHS,
    DEFAULT_RESEARCH_ALLOWLIST,
    DEFAULT_REVIEW_LICENSES,
    DEFAULT_WORKER_PRIORITY,
    DataDirs,
    PolicyConfig,
    Settings,
    _format_toml_value,
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.enums import AutonomyMode, Severity
from app.core.errors import ConfigError


def test_settings_and_policy_defaults() -> None:
    settings = Settings()
    assert settings.max_attempts == 5
    assert settings.human_resume_attempts == 3
    assert settings.module_timeout_minutes == 45
    assert settings.verify_timeout_seconds == 180
    assert settings.autonomy_mode == AutonomyMode.COLLABORATIVE_PARTNER
    assert settings.auto_pilot is False
    assert settings.auto_pilot_max_modules == 3
    assert settings.auto_slice is False
    assert settings.verify_sandbox == "worktree"
    assert settings.merge_strategy == "ff-only"
    assert settings.push_after_pass is False
    assert settings.outer_loop_ci is True
    assert settings.graph_provider == "graphify"
    assert settings.graph_blast_depth == 3
    assert settings.preflight_llm == "off"
    assert settings.techintel_refresh_hours == 24
    assert settings.completion_signals == list(DEFAULT_COMPLETION_SIGNALS)
    assert settings.worker_priority == list(DEFAULT_WORKER_PRIORITY)
    assert settings.daily_budget_usd is None
    assert settings.notify == list(DEFAULT_NOTIFY)
    assert settings.allowed_project_roots == []
    assert settings.protected_paths == list(DEFAULT_PROTECTED_PATHS)
    assert settings.api_host == "127.0.0.1"
    assert settings.api_port == 8420
    assert settings.show_extra_providers is False
    assert settings.security_gates_enabled is False
    assert settings.advanced_workspace_enabled is False

    policy = PolicyConfig()
    assert policy.supply_chain.min_release_age_days == 14
    assert policy.supply_chain.allow_prerelease is False
    assert policy.supply_chain.max_vuln_severity == Severity.MEDIUM
    assert policy.supply_chain.binary_only_python is True
    assert policy.supply_chain.ignore_npm_scripts is True
    assert policy.supply_chain.typosquat_check is True
    assert policy.licenses.allowed == list(DEFAULT_ALLOWED_LICENSES)
    assert policy.licenses.review == list(DEFAULT_REVIEW_LICENSES)
    assert policy.research.allowlist == list(DEFAULT_RESEARCH_ALLOWLIST)
    assert policy.gates.mutation_mode == "off"
    assert policy.gates.red_team_mode == "advisory"
    assert policy.gates.ui_visual == "auto"
    assert policy.gates.strict_mode is False
    assert policy.autonomy.mode == AutonomyMode.COLLABORATIVE_PARTNER


@pytest.mark.parametrize(
    ("field", "invalid_value"),
    [
        ("human_resume_attempts", 0),
        ("human_resume_attempts", 6),
        ("module_timeout_minutes", 4),
        ("module_timeout_minutes", 481),
        ("verify_timeout_seconds", 9),
        ("verify_timeout_seconds", 3601),
        ("auto_pilot_max_modules", 0),
        ("auto_pilot_max_modules", 51),
        ("graph_blast_depth", 0),
        ("graph_blast_depth", 7),
        ("techintel_refresh_hours", 0),
        ("techintel_refresh_hours", 169),
        ("daily_budget_usd", -0.01),
        ("api_port", 1023),
        ("api_port", 65536),
        ("max_attempts", 3),
    ],
)
def test_settings_bound_violations_raise(field: str, invalid_value: Any) -> None:
    with pytest.raises(ValidationError):
        Settings(**{field: invalid_value})


def test_settings_api_host_literal_rejected() -> None:
    all_interfaces = "0.0.0.0"  # noqa: S104
    bad_kwargs: dict[str, Any] = {"api_host": all_interfaces}
    with pytest.raises(ValidationError):
        Settings(**bad_kwargs)


def test_default_data_dir_honors_env_and_fails_when_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom_dir = tmp_path / "custom-gladron"
    monkeypatch.setenv("GLADRON_DATA_DIR", str(custom_dir))
    assert default_data_dir() == custom_dir

    monkeypatch.delenv("GLADRON_DATA_DIR", raising=False)
    local_app = tmp_path / "localapp"
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    assert default_data_dir() == local_app / "Gladron"

    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    with pytest.raises(ConfigError, match="Neither GLADRON_DATA_DIR nor LOCALAPPDATA"):
        default_data_dir()


def test_ensure_data_dirs_creates_all_and_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "test_data_dir"
    dirs = ensure_data_dirs(root)
    assert isinstance(dirs, DataDirs)
    assert dirs.root.is_dir()
    assert dirs.logs.is_dir()
    assert dirs.events.is_dir()
    assert dirs.worktrees.is_dir()
    assert dirs.tools.is_dir()
    assert dirs.cache.is_dir()
    assert dirs.projects.is_dir()
    assert dirs.db_path == root / "gladron.db"
    assert dirs.settings_path == root / "settings.toml"

    dirs2 = ensure_data_dirs(root)
    assert dirs2 == dirs
    assert dirs2.root.is_dir()


def test_load_settings_missing_file_returns_defaults_without_writing(tmp_path: Path) -> None:
    data_dir = tmp_path / "empty_dir"
    settings = load_settings(data_dir)
    assert settings == Settings()
    settings_file = data_dir / "settings.toml"
    assert not settings_file.exists()


def test_load_settings_with_valid_overrides(tmp_path: Path) -> None:
    data_dir = tmp_path / "override_dir"
    data_dir.mkdir(parents=True, exist_ok=True)
    settings_file = data_dir / "settings.toml"
    settings_file.write_text(
        'verify_timeout_seconds = 300\nauto_pilot = true\nworker_priority = ["mcp_file"]\n',
        encoding="utf-8",
    )
    loaded = load_settings(data_dir)
    assert loaded.verify_timeout_seconds == 300
    assert loaded.auto_pilot is True
    assert loaded.worker_priority == ["mcp_file"]
    assert loaded.module_timeout_minutes == 45


def test_load_settings_unknown_key_raises_config_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "unknown_key_dir"
    data_dir.mkdir(parents=True, exist_ok=True)
    settings_file = data_dir / "settings.toml"
    settings_file.write_text('unknown_setting_xyz = "some_value"\n', encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_settings(data_dir)
    assert "unknown_setting_xyz" in str(exc_info.value)


def test_load_settings_broken_toml_raises_config_error(tmp_path: Path) -> None:
    data_dir = tmp_path / "broken_toml_dir"
    data_dir.mkdir(parents=True, exist_ok=True)
    settings_file = data_dir / "settings.toml"
    settings_file.write_text("invalid = [toml unclosed array", encoding="utf-8")
    with pytest.raises(ConfigError) as exc_info:
        load_settings(data_dir)
    assert "Invalid TOML" in str(exc_info.value)


def test_render_settings_toml_and_roundtrip() -> None:
    default_settings = Settings()
    rendered = render_settings_toml(default_settings)

    assert render_settings_toml(default_settings) == rendered
    assert "daily_budget_usd" not in rendered
    assert "enabled_providers" not in rendered
    assert 'auto_pilot = false\n' in rendered
    assert 'autonomy_mode = "collaborative_partner"\n' in rendered

    parsed_dict = tomllib.loads(rendered)
    roundtripped = Settings.model_validate(parsed_dict)
    assert roundtripped == default_settings

    custom_settings = Settings(daily_budget_usd=12.5, auto_slice=True)
    custom_rendered = render_settings_toml(custom_settings)
    assert "daily_budget_usd = 12.5\n" in custom_rendered
    assert "auto_slice = true\n" in custom_rendered
    custom_parsed = tomllib.loads(custom_rendered)
    assert Settings.model_validate(custom_parsed) == custom_settings

    disabled_providers = Settings(enabled_providers=[])
    disabled_parsed = tomllib.loads(render_settings_toml(disabled_providers))
    assert disabled_parsed["enabled_providers"] == []
    restored = Settings.model_validate(disabled_parsed)
    assert "enabled_providers" in restored.model_fields_set
    assert restored.enabled_providers == []


def test_write_default_settings_atomically_without_overwrite(tmp_path: Path) -> None:
    settings_file = tmp_path / "sub" / "settings.toml"
    assert write_default_settings(settings_file) is True
    assert settings_file.is_file()

    initial_content = settings_file.read_text(encoding="utf-8")
    assert write_default_settings(settings_file) is False
    assert settings_file.read_text(encoding="utf-8") == initial_content

    custom_file = tmp_path / "existing.toml"
    custom_file.write_text('custom_content = "preserved"\n', encoding="utf-8")
    assert write_default_settings(custom_file) is False
    assert custom_file.read_text(encoding="utf-8") == 'custom_content = "preserved"\n'


def test_format_toml_value_unsupported_type() -> None:
    with pytest.raises(ValueError, match="Unsupported TOML value type"):
        _format_toml_value(object())


def test_write_default_settings_failure_cleans_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "fail_settings.toml"

    def _broken_replace(_self: Path, _other: Path) -> Path:
        raise OSError("Simulated replace failure")

    monkeypatch.setattr(Path, "replace", _broken_replace)
    with pytest.raises(OSError, match="Simulated replace failure"):
        write_default_settings(target)
    assert not target.exists()


def test_load_policy_reads_real_repo_policy_toml() -> None:
    repo_root = Path(__file__).resolve().parents[2]
    policy_path = repo_root / "policy.toml"
    assert policy_path.is_file()

    policy = load_policy(policy_path)
    assert "pypi.org" in policy.research.allowlist
    assert policy.supply_chain.min_release_age_days == 14
    assert policy.supply_chain.max_vuln_severity == Severity.MEDIUM
    assert policy.autonomy.mode == AutonomyMode.COLLABORATIVE_PARTNER


def test_load_policy_missing_and_unknown_structures(tmp_path: Path) -> None:
    missing_file = tmp_path / "does_not_exist.toml"
    assert load_policy(missing_file) == PolicyConfig()

    dir_as_path = tmp_path / "sub_dir"
    dir_as_path.mkdir(parents=True, exist_ok=True)
    with pytest.raises(ConfigError, match="not a file"):
        load_policy(dir_as_path)

    unknown_table_file = tmp_path / "unknown_table.toml"
    unknown_table_file.write_text(
        '[unknown_section]\nfoo = "bar"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_table:
        load_policy(unknown_table_file)
    assert "unknown_section" in str(exc_table.value)

    unknown_key_file = tmp_path / "unknown_key.toml"
    unknown_key_file.write_text(
        '[supply_chain]\nunknown_supply_opt = 123\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_key:
        load_policy(unknown_key_file)
    assert "unknown_supply_opt" in str(exc_key.value)

    non_table_section = tmp_path / "non_table.toml"
    non_table_section.write_text('supply_chain = "not_a_table"\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="must be a table"):
        load_policy(non_table_section)

    invalid_val_file = tmp_path / "invalid_val.toml"
    invalid_val_file.write_text('[supply_chain]\nmin_release_age_days = -10\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="min_release_age_days"):
        load_policy(invalid_val_file)


def test_error_messages_do_not_contain_file_content(tmp_path: Path) -> None:
    secret_marker = "SUPER_SECRET_TOKEN_ABC_999"

    broken_settings = tmp_path / "secret_settings"
    broken_settings.mkdir(parents=True, exist_ok=True)
    (broken_settings / "settings.toml").write_text(
        f'[table_{secret_marker}\ninvalid = =\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_settings:
        load_settings(broken_settings)
    assert secret_marker not in str(exc_settings.value)

    validation_settings = tmp_path / "val_settings"
    validation_settings.mkdir(parents=True, exist_ok=True)
    (validation_settings / "settings.toml").write_text(
        f'api_port = "not_an_int_{secret_marker}"\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_val_settings:
        load_settings(validation_settings)
    assert secret_marker not in str(exc_val_settings.value)

    broken_policy = tmp_path / "secret_policy.toml"
    broken_policy.write_text(
        f'[gates]\ninvalid = {secret_marker} ==\n',
        encoding="utf-8",
    )
    with pytest.raises(ConfigError) as exc_policy:
        load_policy(broken_policy)
    assert secret_marker not in str(exc_policy.value)
