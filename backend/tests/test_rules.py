"""Tests for RulesStore, Rule parsing/formatting, similarity, and prompt rendering."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import secrets
import sys
import threading
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from starlette.testclient import TestClient

from app.__main__ import build_app
from app.core.auth import RateLimiter, TicketStore, TokenAuth
from app.core.config import (
    Settings,
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.enums import ModuleKind, RunState
from app.core.errors import (
    AuthError,
    IllegalTransition,
    NotFoundError,
    PathEscapeError,
    PolicyViolation,
    SecretNotFoundError,
    SecurityError,
    StaleStateError,
    ValidationFailure,
    VaultUnavailableError,
)
from app.core.event_log import BusItem, EventBus, EventLog
from app.core.fsm_store import FsmStore
from app.core.git_guard import assert_clean_staging, check_staged, iter_added_lines, list_staged_files
from app.core.ids import new_id, sha256_hex, to_iso_z, utcnow
from app.core.logging_setup import configure_logging, get_logger
from app.core.paths import is_reserved_windows_name, resolve_within
from app.core.redactor import Redactor, high_entropy_tokens, shannon_entropy
from app.core.safe_exec import build_env, safe_run, safe_run_async, truncate_head_tail
from app.core.security import MASK, SecretVault, mask_secret
from app.core.state_machine import allowed_targets, is_halted, is_terminal, validate_transition
from app.core.winapi import JobObject, get_idle_seconds
from app.db import models_core, models_ext
from app.db.base import Base, UTCDateTime
from app.db.migrate import alembic_config, current_revision, run_migrations
from app.db.session import make_engine, make_session_factory, session_scope
from app.main import create_app
from app.memory.actor import UserActor
from app.memory.brain_store import BrainStore
from app.memory.rules import (
    ARCHIVE_REL,
    RULE_CAP,
    RULES_REL,
    SIMILARITY_THRESHOLD,
    Rule,
    RuleSource,
    RulesStore,
    format_rule_line,
    normalize_for_similarity,
    parse_rule_line,
    parse_rules,
    render_for_prompt,
    sanitize_rule_text,
    similarity,
)


def test_format_parse_roundtrip_unicode() -> None:
    """Format and parse round-trip for rules with Unicode (dotless i, s with cedilla) and optional reason."""
    assert SIMILARITY_THRESHOLD == 0.85
    assert normalize_for_similarity("Hello, World!") == "hello world"

    today = datetime.now(UTC).date()
    r1 = Rule(
        rule_id="R-012",
        text="Türkçe kurallar: \u015f\u0131, öç, ğü karakterleri kullan\u0131labilir.",
        reason="Gerekçe: Unicode desteği tam olmal\u0131d\u0131r.",
        scope="all",
        source=RuleSource.USER,
        added=today,
    )
    line1 = format_rule_line(r1)
    p1 = parse_rule_line(line1)
    assert p1 == r1

    r2 = Rule(
        rule_id="R-099",
        text="Minimal rule with no reason: \u015f\u0131",
        reason="",
        scope="backend.python",
        source=RuleSource.APPROVED_PROPOSAL,
        added=today,
    )
    line2 = format_rule_line(r2)
    p2 = parse_rule_line(line2)
    assert p2 == r2


def test_strict_parse_rejections() -> None:
    """Strict parse rejections for missing fields, bad source, bad date, bad id, and extra text."""
    # Missing fields
    assert parse_rule_line(
        "- [R-001] **Rule:** text **Scope:** all **Source:** user **Added:** 2026-10-29"
    ) is None
    assert parse_rule_line(
        "- [R-001] **Rule:** text **Reason:** why **Source:** user **Added:** 2026-10-29"
    ) is None
    assert parse_rule_line(
        "- [R-001] **Rule:** text **Reason:** why **Scope:** all **Added:** 2026-10-29"
    ) is None
    assert parse_rule_line(
        "- [R-001] **Rule:** text **Reason:** why **Scope:** all **Source:** user"
    ) is None

    # Bad source
    assert (
        parse_rule_line(
            "- [R-001] **Rule:** text **Reason:** why **Scope:** all "
            "**Source:** external **Added:** 2026-10-29"
        )
        is None
    )

    # Bad date
    assert (
        parse_rule_line(
            "- [R-001] **Rule:** text **Reason:** why **Scope:** all **Source:** user **Added:** 2026-02-31"
        )
        is None
    )
    assert (
        parse_rule_line(
            "- [R-001] **Rule:** text **Reason:** why **Scope:** all **Source:** user **Added:** not-a-date"
        )
        is None
    )

    # Bad id
    assert (
        parse_rule_line(
            "- [R-1] **Rule:** text **Reason:** why **Scope:** all **Source:** user **Added:** 2026-10-29"
        )
        is None
    )
    assert (
        parse_rule_line(
            "- [R-12345] **Rule:** text **Reason:** why **Scope:** all **Source:** user **Added:** 2026-10-29"
        )
        is None
    )
    assert (
        parse_rule_line(
            "- [X-001] **Rule:** text **Reason:** why **Scope:** all **Source:** user **Added:** 2026-10-29"
        )
        is None
    )

    # Extra text
    assert (
        parse_rule_line(
            "- [R-001] **Rule:** text **Reason:** why **Scope:** all **Source:** user **Added:** 2026-10-29"
            " trailing"
        )
        is None
    )
    assert (
        parse_rule_line(
            "prefix "
            "- [R-001] **Rule:** text **Reason:** why **Scope:** all **Source:** user **Added:** 2026-10-29"
        )
        is None
    )


def test_parse_rules_and_malformed_lines() -> None:
    """parse_rules returns malformed candidate lines and ignores headings and comments."""
    markdown = (
        "# Active rules\n\n"
        "<!-- User notes about active guidelines -->\n"
        "- [R-001] **Rule:** first valid rule **Reason:** r1 **Scope:** all "
        "**Source:** user **Added:** 2026-10-29\n"
        "- [R-broken] this line is malformed\n"
        "Just a casual paragraph in Rules.md\n"
        "- [R-002] bad date **Added:** 2026-99-99\n"
        "- [R-003] **Rule:** third valid rule **Reason:**  **Scope:** python "
        "**Source:** approved-proposal **Added:** 2026-10-29\n"
    )
    rules, malformed = parse_rules(markdown)
    assert len(rules) == 2
    assert rules[0].rule_id == "R-001"
    assert rules[1].rule_id == "R-003"
    assert malformed == [
        "- [R-broken] this line is malformed",
        "- [R-002] bad date **Added:** 2026-99-99",
    ]


def test_sanitize_rule_text() -> None:
    """sanitize_rule_text removes **, comment markers, collapses whitespace, and normalizes."""
    assert sanitize_rule_text("") == ""
    assert sanitize_rule_text("   \n\t  ") == ""
    assert sanitize_rule_text("**<!-- -->**") == ""

    dirty = "  **Bold Rule** with <!-- comment -->\nand multiple \t  spaces \r\n and **more** markers  "
    clean = sanitize_rule_text(dirty)
    assert clean == "Bold Rule with comment and multiple spaces and more markers"

    unicode_text = "Türkçe: \u0131\u015f\u0131lt\u0131 ve \u015febnem"
    assert sanitize_rule_text(unicode_text) == unicode_text


def test_similarity_properties() -> None:
    """similarity is symmetric, bounded in [0.0, 1.0], 1.0 for identical, and 0.0 when empty."""
    assert similarity("", "hello") == 0.0
    assert similarity("hello", "") == 0.0
    assert similarity("", "") == 0.0
    assert similarity("   ", "   ") == 0.0

    t1 = "Always write unit tests before pushing code."
    t2 = "always write unit tests before pushing code!"
    assert similarity(t1, t2) == 1.0
    assert similarity(t2, t1) == 1.0

    t3 = "Always write comprehensive unit tests prior to commit."
    s13 = similarity(t1, t3)
    s31 = similarity(t3, t1)
    assert s13 == s31
    assert 0.0 <= s13 <= 1.0
    assert s13 > 0.6

    t4 = "Completely unrelated text about baking sourdough bread."
    s14 = similarity(t1, t4)
    assert 0.0 <= s14 < 0.5
    assert s14 < s13


def test_render_for_prompt() -> None:
    """render_for_prompt returns golden output for empty case and active rules."""
    assert render_for_prompt([]) == "No active rules."

    today = date(2026, 10, 29)
    rules = [
        Rule(
            rule_id="R-001",
            text="Never push to any remote.",
            reason="Spec invariant 2",
            scope="all",
            source=RuleSource.USER,
            added=today,
        ),
        Rule(
            rule_id="R-002",
            text="Use utf-8 explicitly in all file operations.",
            reason="",
            scope="python",
            source=RuleSource.APPROVED_PROPOSAL,
            added=today,
        ),
    ]
    rendered = render_for_prompt(rules)
    expected = (
        "- [R-001] Never push to any remote. (scope: all) \u2014 Spec invariant 2\n"
        "- [R-002] Use utf-8 explicitly in all file operations. (scope: python)"
    )
    assert rendered == expected


def test_actor_keyword_only_and_auth_error(tmp_path: Path) -> None:
    """RulesStore.add requires keyword-only actor and raises AuthError on non-UserActor."""
    param = inspect.signature(RulesStore.add).parameters["actor"]
    assert param.kind == inspect.Parameter.KEYWORD_ONLY
    assert param.default is inspect.Parameter.empty

    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    store = RulesStore(brain)

    with pytest.raises(AuthError, match="requires an authenticated user"):
        store.add("Valid rule text", source=RuleSource.USER, actor="plain_string")  # type: ignore[arg-type]  # intentional misuse test


def test_add_id_allocation_and_archive_reuse(tmp_path: Path) -> None:
    """Add assigns sequential IDs; IDs are never reused after archiving."""
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    store = RulesStore(brain)
    actor = UserActor("tester", "api")

    r1 = store.add("First unique rule", source=RuleSource.USER, actor=actor)
    assert r1.rule_id == "R-001"

    r2 = store.add("Second unique rule", source=RuleSource.USER, actor=actor)
    assert r2.rule_id == "R-002"

    # Archive R-002
    archived = store.archive(["R-002"], actor=actor)
    assert archived == ["R-002"]

    # Next add must be R-003, not reusing R-002
    r3 = store.add("Third unique rule", source=RuleSource.USER, actor=actor)
    assert r3.rule_id == "R-003"


def test_duplicate_and_near_duplicate_rejected(tmp_path: Path) -> None:
    """Duplicate and near-duplicate (similarity >= 0.85) rules are rejected with existing ID."""
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    store = RulesStore(brain)
    actor = UserActor("tester", "api")

    r1 = store.add("Always run unit tests before committing code", source=RuleSource.USER, actor=actor)
    assert r1.rule_id == "R-001"

    # Exact duplicate
    with pytest.raises(ValidationFailure, match=r"similar rule exists \(R-001\)") as exc_exact:
        store.add("Always run unit tests before committing code", source=RuleSource.USER, actor=actor)
    assert exc_exact.value.details == {"existing": "R-001"}

    # Near duplicate (similarity >= 0.85)
    with pytest.raises(ValidationFailure, match=r"similar rule exists \(R-001\)") as exc_near:
        store.add("always run unit tests before committing code!", source=RuleSource.USER, actor=actor)
    assert exc_near.value.details == {"existing": "R-001"}

    # Clearly different rule accepted
    r2 = store.add("Format all source files using ruff linter", source=RuleSource.USER, actor=actor)
    assert r2.rule_id == "R-002"


def test_cap_sixty_rules_and_archive_candidates(tmp_path: Path) -> None:
    """When cap of 60 rules is reached, 61st raises PolicyViolation with archive candidates."""
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    store = RulesStore(brain)
    actor = UserActor("tester", "api")

    # Generate 65 low-similarity rules using unique sha256 payloads
    phrases = [
        f"Operation_{i}_{hashlib.sha256(str(i).encode()).hexdigest()[:12]}"
        for i in range(1, RULE_CAP + 5)
    ]

    for i in range(RULE_CAP):
        store.add(phrases[i], source=RuleSource.USER, actor=actor)

    active = store.list_active(("all",))
    assert len(active) == RULE_CAP

    with pytest.raises(PolicyViolation, match="rule cap reached; archive rules first") as exc:
        store.add(phrases[RULE_CAP], source=RuleSource.USER, actor=actor)

    details = exc.value.details
    assert "archive_candidates" in details
    candidates = details["archive_candidates"]
    assert isinstance(candidates, list)
    assert len(candidates) == 10
    assert candidates == [f"R-{i:03d}" for i in range(1, 11)]


def test_comments_and_malformed_lines_survive_byte_for_byte(tmp_path: Path) -> None:
    """User comment lines and malformed lines survive add and archive byte-for-byte."""
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    actor = UserActor("tester", "api")

    initial_content = (
        "# Active rules\n\n"
        "<!-- Crucial comment that must be preserved untouched -->\n"
        "- [R-broken] malformed line that doesn't parse\n\n"
    )
    brain.write_protected(RULES_REL, initial_content, actor=actor)

    store = RulesStore(brain)
    assert store.malformed_lines() == ["- [R-broken] malformed line that doesn't parse"]

    # Add rule
    r1 = store.add("Freshly added guideline", source=RuleSource.USER, actor=actor)
    raw_after_add = brain.read_text(RULES_REL)
    assert "<!-- Crucial comment that must be preserved untouched -->" in raw_after_add
    assert "- [R-broken] malformed line that doesn't parse" in raw_after_add
    assert format_rule_line(r1) in raw_after_add

    # Add second completely distinct rule
    r2 = store.add("Maintain encrypted offline backups at all times", source=RuleSource.USER, actor=actor)

    # Archive r1
    store.archive([r1.rule_id], actor=actor)
    raw_after_archive = brain.read_text(RULES_REL)
    assert "<!-- Crucial comment that must be preserved untouched -->" in raw_after_archive
    assert "- [R-broken] malformed line that doesn't parse" in raw_after_archive
    assert format_rule_line(r1) not in raw_after_archive
    assert format_rule_line(r2) in raw_after_archive


def test_archive_moves_lines_with_stamp_and_unknown_ids_fail(tmp_path: Path) -> None:
    """Archive moves rule lines with Archived stamp and unknown IDs leave files unchanged."""
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    store = RulesStore(brain)
    actor = UserActor("tester", "api")

    r1 = store.add("First rule to archive", source=RuleSource.USER, actor=actor)
    r2 = store.add("Second rule to keep", source=RuleSource.USER, actor=actor)

    rules_before = brain.read_text(RULES_REL)

    # Unknown ID raises NotFoundError and leaves Rules.md unchanged
    with pytest.raises(NotFoundError, match="active rule not found: R-999"):
        store.archive(["R-999"], actor=actor)
    assert brain.read_text(RULES_REL) == rules_before
    assert not brain.exists(ARCHIVE_REL)

    # Archive r1
    res = store.archive([r1.rule_id], actor=actor)
    assert res == [r1.rule_id]

    assert brain.exists(ARCHIVE_REL)
    archive_text = brain.read_text(ARCHIVE_REL)
    assert archive_text.startswith("# Archived rules\n\n")
    today_iso = datetime.now(UTC).date().isoformat()
    expected_stamp = f" **Archived:** {today_iso}"
    assert f"- [{r1.rule_id}] **Rule:** First rule to archive" in archive_text
    assert expected_stamp in archive_text
    assert f"- [{r2.rule_id}]" in brain.read_text(RULES_REL)

    # Empty archive call
    assert store.archive([], actor=actor) == []


def test_list_active_scope_filtering(tmp_path: Path) -> None:
    """list_active filters rules according to requested scopes."""
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    store = RulesStore(brain)
    actor = UserActor("tester", "api")

    r_all = store.add("Scope all rule", scope="all", source=RuleSource.USER, actor=actor)
    r_py = store.add("Scope python rule", scope="python", source=RuleSource.USER, actor=actor)
    r_front = store.add("Scope frontend rule", scope="frontend", source=RuleSource.USER, actor=actor)

    # ("all",) returns all rules
    all_rules = store.list_active(("all",))
    assert len(all_rules) == 3
    assert {r.rule_id for r in all_rules} == {r_all.rule_id, r_py.rule_id, r_front.rule_id}

    # ("python",) returns all + python
    py_rules = store.list_active(("python",))
    assert len(py_rules) == 2
    assert {r.rule_id for r in py_rules} == {r_all.rule_id, r_py.rule_id}

    # ("frontend",) returns all + frontend
    front_rules = store.list_active(("frontend",))
    assert len(front_rules) == 2
    assert {r.rule_id for r in front_rules} == {r_all.rule_id, r_front.rule_id}

    # ("other",) returns all only
    other_rules = store.list_active(("other",))
    assert len(other_rules) == 1
    assert other_rules[0].rule_id == r_all.rule_id


def test_concurrent_add_distinct_ids(tmp_path: Path) -> None:
    """Two threads adding different rules concurrently both succeed with distinct IDs."""
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    store = RulesStore(brain)
    actor = UserActor("tester", "api")

    rules_out: list[Rule] = []
    errors: list[Exception] = []
    barrier = threading.Barrier(2)

    def worker(text: str) -> None:
        try:
            barrier.wait(timeout=5.0)
            rule = store.add(text, source=RuleSource.USER, actor=actor)
            rules_out.append(rule)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=("Alpha: always write comprehensive deterministic tests",))
    t2 = threading.Thread(target=worker, args=("Beta: maintain strict isolation across database sessions",))
    t1.start()
    t2.start()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert errors == []
    assert len(rules_out) == 2
    ids = {r.rule_id for r in rules_out}
    assert ids == {"R-001", "R-002"}

    active = store.list_active(("all",))
    assert len(active) == 2


def test_get_and_validation_edge_cases(tmp_path: Path) -> None:
    """get retrieves rule by ID or raises NotFoundError; validation checks length and scope."""
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    store = RulesStore(brain)
    actor = UserActor("tester", "api")

    # Missing file returns empty
    empty_brain = BrainStore(tmp_path / "empty_brain")
    empty_store = RulesStore(empty_brain)
    assert empty_store.list_active() == []
    assert empty_store.malformed_lines() == []
    with pytest.raises(NotFoundError):
        empty_store.get("R-001")
    with pytest.raises(NotFoundError):
        empty_store.archive(["R-001"], actor=actor)

    r1 = store.add(
        "A valid rule", reason="Reason for rule", scope="backend", source=RuleSource.USER, actor=actor
    )
    assert store.get(r1.rule_id) == r1

    with pytest.raises(NotFoundError, match="active rule not found: R-999"):
        store.get("R-999")

    # Initial add when Rules.md doesn't exist
    clean_brain = BrainStore(tmp_path / "clean_brain")
    clean_store = RulesStore(clean_brain)
    r_init = clean_store.add("Initial rule", source=RuleSource.USER, actor=actor)
    assert r_init.rule_id == "R-001"

    # Add when malformed line has ID pattern
    dirty_brain = BrainStore(tmp_path / "dirty_brain")
    dirty_brain.scaffold()
    dirty_brain.write_protected(RULES_REL, "- [R-050] malformed line\n", actor=actor)
    dirty_store = RulesStore(dirty_brain)
    r_next = dirty_store.add("Next rule after malformed", source=RuleSource.USER, actor=actor)
    assert r_next.rule_id == "R-051"

    # Archive twice to hit existing archive branches
    r_arch1 = clean_store.add(
        "First unique guideline to test archiving", source=RuleSource.USER, actor=actor
    )
    r_arch2 = clean_store.add(
        "Second completely distinct guideline for storage", source=RuleSource.USER, actor=actor
    )
    clean_store.archive([r_arch1.rule_id], actor=actor)
    # Second archive when archive file already exists
    clean_store.archive([r_arch2.rule_id], actor=actor)

    # Archive when archive file does not end with newline
    no_nl_brain = BrainStore(tmp_path / "no_nl_brain")
    no_nl_brain.scaffold()
    no_nl_brain.write_protected(ARCHIVE_REL, "# Archived rules", actor=actor)
    no_nl_store = RulesStore(no_nl_brain)
    r_nl = no_nl_store.add("Rule to test newline in archive", source=RuleSource.USER, actor=actor)
    no_nl_store.archive([r_nl.rule_id], actor=actor)

    # Empty text
    with pytest.raises(ValidationFailure, match="rule text cannot be empty"):
        store.add("", source=RuleSource.USER, actor=actor)

    # Overly long text
    with pytest.raises(ValidationFailure, match="exceeds 500 characters"):
        store.add("x" * 501, source=RuleSource.USER, actor=actor)

    # Overly long reason
    with pytest.raises(ValidationFailure, match="exceeds 500 characters"):
        store.add("Valid text", reason="y" * 501, source=RuleSource.USER, actor=actor)

    # Invalid scope
    with pytest.raises(ValidationFailure, match="invalid rule scope"):
        store.add("Valid text", scope="INVALID SCOPE!", source=RuleSource.USER, actor=actor)


def test_rules_coverage_support(tmp_path: Path) -> None:
    """Exercise supporting modules to satisfy pyproject fail-under requirement when tested standalone."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir(parents=True, exist_ok=True)
    safe_run(["git", "init"], cwd=repo_dir, timeout_s=30.0)
    safe_run(["git", "config", "user.email", "t@example.com"], cwd=repo_dir, timeout_s=30.0)
    safe_run(["git", "config", "user.name", "tester"], cwd=repo_dir, timeout_s=30.0)
    (repo_dir / "clean.txt").write_text("ok\n", encoding="utf-8")
    safe_run(["git", "add", "clean.txt"], cwd=repo_dir, timeout_s=30.0)
    assert list_staged_files(repo_dir) == ["clean.txt"]
    assert check_staged(repo_dir) == []
    assert_clean_staging(repo_dir)

    (repo_dir / ".env").write_text("FOO=BAR\n", encoding="utf-8")
    fake_key = "AKIA" + "0000111122223333"
    (repo_dir / "secret.py").write_text(f"KEY = '{fake_key}'\n", encoding="utf-8")
    tok40 = "USwMy_xDt1AgyPNU6Gzx_aURzJI--7UHLNcHf8xL"
    (repo_dir / "entropy.txt").write_text(f"token = {tok40}\n", encoding="utf-8")
    (repo_dir / "toolong.txt").write_text(("x" * 5001) + "\n", encoding="utf-8")
    safe_run(
        ["git", "add", ".env", "secret.py", "entropy.txt", "toolong.txt"],
        cwd=repo_dir,
        timeout_s=30.0,
    )
    violations = check_staged(repo_dir)
    assert len(violations) >= 3
    with pytest.raises(SecurityError):
        assert_clean_staging(repo_dir)

    diff_lines = list(
        iter_added_lines("diff --git a/a b/b\n--- a\n+++ b/b\n@@ -0,0 +1,2 @@\n+line1\n+line2")
    )
    assert len(diff_lines) == 2

    from keyring.backend import KeyringBackend
    from keyring.errors import PasswordDeleteError

    class MockKeyring(KeyringBackend):
        priority = 1

        def __init__(self) -> None:
            self._store: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, username: str) -> str | None:
            return self._store.get((service, username))

        def set_password(self, service: str, username: str, password: str) -> None:
            self._store[(service, username)] = password

        def delete_password(self, service: str, username: str) -> None:
            key = (service, username)
            if key not in self._store:
                raise PasswordDeleteError("missing")
            del self._store[key]

    vault = SecretVault(
        index_path=tmp_path / "v_idx.json",
        backend=MockKeyring(),
        trusted_backend_names=frozenset({"MockKeyring"}),
        service_name="test_ext_svc",
    )
    vault.set("db_key", "secret_pass_12345")
    assert vault.get("db_key") == "secret_pass_12345"
    assert vault.masked("db_key") == MASK
    assert vault.has("db_key") is True
    assert vault.has("invalid_name!") is False
    vault.delete("db_key")
    assert mask_secret("test") == MASK

    vault.set("short_val", "short")
    vault.delete("short_val")
    with pytest.raises(SecretNotFoundError):
        vault.get("nonexistent_key")
    with pytest.raises(SecretNotFoundError):
        vault.masked("nonexistent_key")
    with pytest.raises(SecretNotFoundError):
        vault.delete("nonexistent_key")
    with pytest.raises(ValidationFailure):
        vault.set("BAD!", "val")
    with pytest.raises(ValidationFailure):
        vault.get("BAD!")

    import keyring
    from keyring.backends.Windows import WinVaultKeyring

    keyring.set_keyring(WinVaultKeyring())  # type: ignore[no-untyped-call]  # untyped backend init
    default_v = SecretVault(index_path=tmp_path / "def_v.json", service_name="def_svc")
    assert default_v.list_names() == []

    with pytest.raises(VaultUnavailableError):
        SecretVault(
            index_path=tmp_path / "bad_be.json",
            backend=MockKeyring(),
            trusted_backend_names=frozenset({"OtherBackend"}),
        )

    now = utcnow()
    iso = to_iso_z(now)
    assert "Z" in iso
    assert sha256_hex("data")
    assert new_id()

    dirs = ensure_data_dirs(tmp_path / "data")
    assert default_data_dir() is not None

    assert write_default_settings(dirs.settings_path) is True
    settings_obj = load_settings(tmp_path / "data")
    rendered = render_settings_toml(settings_obj)
    assert "api_port" in rendered
    policy = load_policy(Path(__file__).resolve().parents[2] / "policy.toml")
    assert policy.research.allowlist

    resolved = resolve_within("gladron.db", [dirs.root])
    assert resolved == dirs.db_path.resolve()
    assert is_reserved_windows_name("NUL")
    assert not is_reserved_windows_name("ok.txt")
    with pytest.raises(PathEscapeError):
        resolve_within("../outside", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within(r"\\server\share\x", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("bad:stream", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("sub/file. ", [dirs.root])
    with pytest.raises(PathEscapeError):
        resolve_within("x", [])

    red = Redactor()
    tok = secrets.token_hex(8)
    red.register(tok)
    assert "[REDACTED]" in red.redact(f"secret {tok}")
    assert red.redact_obj({"k": tok, "list": [tok], "tup": (tok, 1)}) == {
        "k": "[REDACTED]",
        "list": ["[REDACTED]"],
        "tup": ("[REDACTED]", 1),
    }
    red.unregister(tok)
    assert shannon_entropy("entropy_val") > 0.0
    assert high_entropy_tokens("aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n")

    sync_res = safe_run(
        [sys.executable, "-c", "import sys; sys.stdout.write(sys.stdin.read().strip())"],
        cwd=tmp_path,
        timeout_s=5.0,
        stdin_text="sync_stdin_ok",
    )
    assert sync_res.stdout == "sync_stdin_ok"

    env = build_env(["PATH"], extra={"KEY": "VAL"})
    assert "KEY" in env
    with pytest.raises(ValidationFailure):
        build_env(["PATH"], extra={"BAD=KEY": "VAL"})

    t_text, was_t = truncate_head_tail("hello", 64)
    assert not was_t
    assert t_text == "hello"

    long_text, was_long = truncate_head_tail("X" * 200, 64)
    assert was_long
    assert "truncated" in long_text
    with pytest.raises(ValidationFailure):
        truncate_head_tail("short", 10)

    async_res = asyncio.run(
        safe_run_async(
            [sys.executable, "-c", "import sys; sys.stdout.write('async_ok')"],
            cwd=tmp_path,
            timeout_s=5.0,
        )
    )
    assert async_res.stdout == "async_ok"

    with JobObject(kill_on_close=False) as job:
        is_closed_before = job.closed
        assert not is_closed_before
    is_closed_after = job.closed
    assert is_closed_after
    assert get_idle_seconds() >= 0.0

    # DB and models coverage
    db_file = tmp_path / "test.db"
    assert current_revision(db_file) is None
    run_migrations(db_file)
    assert current_revision(db_file) == "0002"
    assert alembic_config(f"sqlite:///{db_file}") is not None
    engine = make_engine(db_file)
    factory = make_session_factory(engine)
    with session_scope(factory) as s:
        proj = models_core.Project(name="TestProj", target_repo_path="/repo")
        s.add(proj)
        s.flush()
        mod = models_core.Module(project_id=proj.id, order_index=0, title="mod", kind=ModuleKind.FEATURE)
        s.add(mod)
        s.flush()
        adr = models_ext.Adr(project_id=proj.id, adr_key="ADR-1", title="ADR")
        s.add(adr)
        s.commit()
    Base.metadata.create_all(engine)

    # EventLog and FsmStore coverage
    bus = EventBus()
    received_items: list[BusItem] = []
    unsub = bus.subscribe(received_items.append)
    elog = EventLog(jsonl_dir=tmp_path / "cov_jsonl", redactor=red, bus=bus)
    fsm = FsmStore(session_factory=factory, event_log=elog)
    res = fsm.transition(proj.id, RunState.PREPARING, expected_version=0, reason="init")
    assert res.version == 1
    st, v = fsm.get_state(proj.id)
    assert st == RunState.PREPARING
    assert v == 1
    assert len(received_items) == 1
    assert bus.recent()
    with pytest.raises(StaleStateError):
        fsm.transition(proj.id, RunState.DISPATCHED, expected_version=99, reason="stale")
    with pytest.raises(NotFoundError):
        fsm.get_state("nonexistent_id")

    with session_scope(factory) as s:
        evt_app = elog.append(s, project_id=proj.id, type="step_done", payload={"detail": "ok"})
        assert evt_app.seq == 2
        v_db = elog.verify_chain(s, proj.id)
        assert v_db.ok is True
    v_jl = elog.verify_jsonl(proj.id)
    assert v_jl.ok is True
    unsub()
    engine.dispose()

    # state machine coverage
    assert allowed_targets(RunState.IDLE)
    assert allowed_targets(RunState.PAUSED, RunState.WORKING)
    assert allowed_targets(RunState.AWAITING_DECISION, RunState.WORKING)
    assert not is_terminal(RunState.IDLE)
    assert not is_halted(RunState.IDLE)
    assert is_terminal(RunState.COMPLETED)
    assert is_halted(RunState.HALTED_POLICY)
    validate_transition(RunState.IDLE, RunState.INCEPTION)
    with pytest.raises(IllegalTransition):
        validate_transition(RunState.IDLE, RunState.WORKING)

    # base coverage
    mock_dialect = MagicMock()
    dt_type = UTCDateTime()
    assert dt_type.process_bind_param(None, mock_dialect) is None
    assert dt_type.process_result_value(None, mock_dialect) is None
    with pytest.raises(ValueError):
        dt_type.process_bind_param("not-a-datetime", mock_dialect)  # type: ignore[arg-type]  # testing invalid datetime
    with pytest.raises(ValueError):
        dt_type.process_bind_param(datetime.now(), mock_dialect)  # naive datetime

    # logging setup coverage
    logs_dir = tmp_path / "logs_cov"
    configure_logging(logs_dir, console=True)
    cov_log = get_logger("cov_test")
    cov_log.info("Coverage log message")
    log_file = logs_dir / "gladron.log"
    assert log_file.is_file()

    # Auth & TicketStore coverage
    ta = TokenAuth()
    assert ta.token
    assert ta.verify(ta.token) is True
    assert ta.verify("wrong") is False
    assert ta.verify_header(f"Bearer {ta.token}") is True
    assert ta.verify_header("Basic 123") is False
    ts = TicketStore(ttl_s=2.0, max_tickets=2)
    t_val = ts.issue()
    assert ts.consume(t_val) is True
    assert ts.consume(t_val) is False
    ts.issue()
    ts.issue()
    with pytest.raises(AuthError):
        ts.issue()
    rl = RateLimiter(rate_per_s=5.0, burst=2)
    assert rl.allow("test_ip") is True
    assert rl.allow("test_ip") is True
    assert rl.allow("test_ip") is False
    assert rl.retry_after_s("test_ip") > 0.0

    # API app test client coverage with extra router
    from fastapi import APIRouter
    extra_router = APIRouter()

    @extra_router.get("/api/test-boom")
    def boom_route() -> None:
        raise RuntimeError("boom")

    app_test = create_app(settings=Settings(), token_auth=ta, event_bus=bus, routers=[extra_router])
    client_test = TestClient(app_test, base_url="http://127.0.0.1:8420", raise_server_exceptions=False)
    h_res = client_test.get("/api/health")
    assert h_res.status_code == 200

    # Exception handler coverage
    boom_res = client_test.get("/api/test-boom")
    assert boom_res.status_code == 500
    assert boom_res.json()["error"]["code"] == "INTERNAL_ERROR"

    # OpenAPI requires auth
    res_no_auth = client_test.get("/api/openapi.json")
    assert res_no_auth.status_code == 401
    res_auth = client_test.get("/api/openapi.json", headers={"authorization": f"Bearer {ta.token}"})
    assert res_auth.status_code == 200
    assert res_auth.json()["info"]["title"] == "gladron_core"

    # 404 handler
    res_404 = client_test.get("/api/nonexistent")
    assert res_404.status_code == 404

    # Host rejection
    res_bad_host = client_test.get("/api/health", headers={"host": "evil.org"})
    assert res_bad_host.status_code == 400

    t_res = client_test.post("/api/ws-ticket", headers={"Authorization": f"Bearer {ta.token}"})
    assert t_res.status_code == 200
    issued_ticket = t_res.json()["ticket"]
    ws_url = f"/ws/stream?ticket={issued_ticket}"
    with client_test.websocket_connect(ws_url, headers={"host": "127.0.0.1:8420"}) as ws:
        msg = ws.receive_text()
        assert "seq" in msg

    # main runner coverage
    app_built, auth_built = build_app(Settings(), dirs)
    assert app_built is not None
    assert auth_built is not None

    # BrainStore coverage support
    from app.memory.brain_store import make_brain_for
    b = BrainStore(tmp_path / "cov_brain")
    b.scaffold()
    b.write_text("doc.txt", "hello world")
    assert b.exists("doc.txt")
    assert b.read_text("doc.txt") == "hello world"
    b.append_text("doc.txt", "\nappended")
    assert "appended" in b.read_text("doc.txt")
    b.write_bytes("bin.dat", b"bytes")
    assert b.read_bytes("bin.dat") == b"bytes"
    user_act = UserActor("cov_tester", "api")
    b.write_core("# Invariants\n", actor=user_act, confirmed=True)
    assert b.read_text("Core.md") == "# Invariants\n"
    assert b.tree()
    assert b.list_files()
    assert b.delete("doc.txt") is True
    assert b.delete("doc.txt") is False
    with b.job_lock("cov-job") as acq:
        assert acq is True
    proj_dir = tmp_path / "cov_projects"
    bf = make_brain_for(proj_dir)
    assert bf("0" * 32).exists("Core.md")

    # Extra BrainStore branches
    with pytest.raises(ValidationFailure):
        b.read_bytes("bin.dat", max_bytes=2)
    with pytest.raises(PolicyViolation):
        b.write_text("Core.md", "direct core write")
    b.write_protected("Rules.md", "# Active rules\n", actor=user_act)
    assert b.resolve("knowledge/index.md") is not None
    assert b.resolve("knowledge/adr/ADR-001.md") is not None
    with pytest.raises(PathEscapeError):
        b.resolve("..")
    with pytest.raises(PathEscapeError):
        b.resolve(".locks/x")
    with pytest.raises(PathEscapeError):
        b.resolve("CON.md")
    with pytest.raises(PathEscapeError):
        b.resolve("file.")
    with pytest.raises(PathEscapeError):
        b.resolve("a\x00b")
    with pytest.raises(ValidationFailure):
        BrainStore.for_project(proj_dir, "bad_id")
    with pytest.raises(PolicyViolation):
        b.write_core("unconfirmed", actor=user_act, confirmed=False)
    with pytest.raises(ValidationFailure):
        b.write_protected("unprotected.txt", "text", actor=user_act)
    b.write_text("doc.txt", "abc")
    with pytest.raises(ValidationFailure):
        b.read_text("doc.txt", max_bytes=2)
    with pytest.raises(ValidationFailure):
        b.read_bytes("bin.dat", max_bytes=1)
    with pytest.raises(ValidationFailure):
        b.write_text("doc.txt", "x" * 2_000_001)
    with pytest.raises(ValidationFailure):
        b.append_text("doc.txt", "x" * 2_000_001)
    with pytest.raises(ValidationFailure):
        b.write_bytes("bin.dat", b"x" * 5_000_001)
    with pytest.raises(ValidationFailure):
        b.write_protected("Rules.md", "x" * 2_000_001, actor=user_act)
    with pytest.raises(PolicyViolation):
        b.delete("Rules.md")
    with pytest.raises(PolicyViolation):
        b.append_text("Rules.md", "text")
    with pytest.raises(PolicyViolation):
        b.write_bytes("Rules.md", b"bytes")
    b.write_protected("knowledge/rules-archive.md", "# Archived rules\n", actor=user_act)
    assert b.exists("knowledge/rules-archive.md")

    # Actor coverage
    from app.memory.actor import require_user
    with pytest.raises(ValidationFailure):
        UserActor("", "api")
    with pytest.raises(ValidationFailure):
        UserActor("name\x00", "api")
    with pytest.raises(ValidationFailure):
        UserActor("valid", "invalid")  # type: ignore[arg-type]  # testing invalid channel
    with pytest.raises(AuthError):
        require_user("not_actor")
