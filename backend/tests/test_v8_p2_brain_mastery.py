"""V8-P2 offline tests: ReFold K=8, CacheLint, PassageRetriever, LessonStore, Auditor, Checkpoint."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from app.core.ids import sha256_hex
from app.llm.types import LLMMessage
from app.memory.brain_hygiene import (
    evaluate_graduated_rules,
    graduate_rule_to_linter,
    record_verified_lesson,
)
from app.memory.brain_selftest import BrainSelfTestCase, run_brain_selftest
from app.memory.brain_store import BrainStore
from app.memory.checkpoint import run_session_checkpoint
from app.memory.context_builder import (
    BatchCompactionPolicy,
    CacheLintError,
    CompactionState,
    HistoryTurn,
    compile_cache_stable_prompt,
    lint_zone_a_prefix,
    load_glob_scoped_rules,
)
from app.memory.lesson_store import (
    AstAnchor,
    LessonStore,
    SecretInLessonError,
    VaultMismatchError,
    compute_symbol_sha256,
    load_brain_profile,
    save_brain_profile,
)
from app.memory.memory_audit import audit_brain_memory
from app.memory.passage_retriever import PASSAGE_INDEX_DB, PassageRetriever


def _prefix_sha(messages: list[LLMMessage], count: int) -> str:
    payload = json.dumps(
        [{"role": m.role, "content": m.content} for m in messages[:count]],
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def test_refold_k8_prefix_invariance_and_cache_lint(tmp_path: Path) -> None:
    zone_a = "## Invariants\n1. Never push.\n\n## Active rules\n- Use pathlib.\n"
    policy = BatchCompactionPolicy(
        trigger_tokens=50_000,
        target_tokens=2_000,
        keep_recent_turns=2,
        fold_cadence_k=8,
    )
    history: list[HistoryTurn] = []
    state: CompactionState | None = None

    # Turns 1..7: strictly monotonic Zone B, ZERO in-place mutations to prior messages
    prev_msgs: list[LLMMessage] | None = None
    for t in range(1, 8):
        history.append(
            HistoryTurn(
                role="user" if t % 2 == 1 else "assistant",
                content=f"Turn {t} output:\n```python\n" + ("x = 1\n" * 20) + "```",
                message_id=f"m{t}",
            )
        )
        prompt, state = compile_cache_stable_prompt(
            zone_a_system=zone_a,
            history=history,
            current_tail=LLMMessage(role="user", content=f"Next {t}"),
            policy=policy,
            prior_state=state,
            strict_zone_a=True,
        )
        assert not prompt.compaction_performed
        assert prompt.prefix_stable
        assert prompt.fold_count == 0
        msgs = [LLMMessage(role="system", content=prompt.zone_a_system), *prompt.zone_b_history]
        if prev_msgs is not None:
            assert _prefix_sha(msgs, len(prev_msgs)) == _prefix_sha(prev_msgs, len(prev_msgs))
        prev_msgs = msgs

    # Turn 8 (K=8): executes ONE clean fold into CompactionState
    history.append(HistoryTurn(role="assistant", content="Turn 8 final observation", message_id="m8"))
    prompt8, state8 = compile_cache_stable_prompt(
        zone_a_system=zone_a,
        history=history,
        current_tail=LLMMessage(role="user", content="Next 8"),
        policy=policy,
        prior_state=state,
        strict_zone_a=True,
    )
    assert prompt8.compaction_performed
    assert not prompt8.prefix_stable
    assert prompt8.fold_count == 1
    assert state8.fold_count == 1
    assert state8.compacted_summary is not None

    # CacheLint catches ISO timestamps, learned markers, and >400-tok root rules
    dirty_zone_a = "## Active rules\n- Rule <!-- learned:2026-11-24T00:00:00Z fp:abc -->\n"
    report = lint_zone_a_prefix(dirty_zone_a)
    assert not report.ok
    assert any("learned_metadata_comment" in w for w in report.warnings)
    with pytest.raises(CacheLintError):
        compile_cache_stable_prompt(
            zone_a_system=dirty_zone_a,
            history=(),
            current_tail=LLMMessage(role="user", content="hi"),
            strict_zone_a=True,
        )

    bloated_rules = "## Active rules\n" + "\n".join(
        f"- Rule number {i} with extra words to exceed budget" for i in range(60)
    )
    rep_bloat = lint_zone_a_prefix(bloated_rules)
    assert not rep_bloat.ok
    assert any("rules_token_overflow" in w for w in rep_bloat.warnings)

    # Hygiene: no timestamps in Rules.md + glob-scoped .agents/rules/*.md + graduated rules check
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    repo = tmp_path / "repo"
    repo.mkdir()
    record_verified_lesson(
        brain,
        failure_fingerprint="fp_scope1",
        gate="mypy",
        error_summary="Custom API error",
        fix_summary="Always validate request DTO",
        auto_promote_rule=True,
        path_glob="backend/app/api/**",
        repo_root=repo,
    )
    record_verified_lesson(
        brain,
        failure_fingerprint="fp_scope1",
        gate="mypy",
        error_summary="Custom API error",
        fix_summary="Always validate request DTO",
        auto_promote_rule=True,
        path_glob="backend/app/api/**",
        repo_root=repo,
    )
    rules_text = brain.read_text("Rules.md")
    assert "<!-- learned:" not in rules_text
    scoped = load_glob_scoped_rules(repo, ["backend/app/api/chats.py"])
    assert "Always validate request DTO" in scoped

    graduate_rule_to_linter(brain, gate="ruff", error_summary="Do not use shell=True in subprocess")
    (repo / "bad.py").write_text("subprocess.run('dir', shell=True)\n", encoding="utf-8")
    violations = evaluate_graduated_rules(brain, repo, ["bad.py"])
    assert len(violations) == 1
    assert "forbid-shell-true" in violations[0]


def test_passage_retriever_tr_en_ack_gate_rare_idf_sensitive_and_sha_freshness(tmp_path: Path) -> None:
    brain_root = tmp_path / "brain"
    brain_root.mkdir()
    (brain_root / "DECISIONS.md").write_text(
        (
            "# Decisions\n\n## ADR-0007 Auth Policy\n"
            "Sistem \u00e7al\u0131\u015fma kurallar\u0131 ADR-0007 ile kilitlidir.\n"
        ),
        encoding="utf-8",
        newline="\n",
    )
    (brain_root / "Threads.md").write_text(
        "# Threads\n\n## Caching\nReFold K=8 prefix cache purity keeps KV hits high.\n",
        encoding="utf-8",
        newline="\n",
    )
    # Sensitive folder MUST be excluded
    kasa_dir = brain_root / "🔐 Kasa"
    kasa_dir.mkdir()
    (kasa_dir / "bank.md").write_text(
        "# Bank\nSecret token ADR-0007 top secret password.\n",
        encoding="utf-8",
        newline="\n",
    )

    retriever = PassageRetriever(brain_root / PASSAGE_INDEX_DB, [brain_root])
    assert retriever.index_all() >= 2

    # 1. Turkish stemming + hyphenated ID preservation
    hit_tr = retriever.retrieve("ADR-0007 \u00e7al\u0131\u015f\u0131yor mu?")
    assert len(hit_tr.passages) >= 1
    assert any("ADR-0007" in p.text for p in hit_tr.passages)
    assert not any("Kasa" in p.source_path for p in hit_tr.passages)

    # 2. ACK-word zero-injection gate (TR & EN)
    for ack in ("tamam", "ok", "evet!", "thanks", "LGTM"):
        ack_res = retriever.retrieve(ack)
        assert ack_res.passages == []
        assert ack_res.skipped_reason == "ack_message"
        assert ack_res.estimated_tokens == 0

    # 3. Long-prompt rare-IDF reduction (> 400 chars)
    long_prompt = ("generic filler words repeated many times " * 15) + " ADR-0007"
    assert len(long_prompt) > 400
    long_res = retriever.retrieve(long_prompt)
    assert len(long_res.passages) >= 1
    assert any("ADR-0007" in p.text for p in long_res.passages)

    # 4. Stale source_sha256 exclusion after file modification on disk
    (brain_root / "DECISIONS.md").write_text(
        "# Decisions\n\n## ADR-0007 Updated\nModified on disk without reindex.\n",
        encoding="utf-8",
        newline="\n",
    )
    stale_res = retriever.retrieve("ADR-0007")
    assert stale_res.passages == []
    assert stale_res.stale_excluded_count >= 1


def test_lesson_store_vault_binding_secrets_3session_coremem_and_dead_weight(tmp_path: Path) -> None:
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    brain_root = tmp_path / "brain"

    # 1. Vault binding mismatch rejection
    store = LessonStore(brain_root, repo_a)
    with pytest.raises(VaultMismatchError):
        LessonStore(brain_root, repo_b)

    # 2. Fail-closed secret rejection
    with pytest.raises(SecretInLessonError):
        store.stage_candidate(
            slug="bad-secret",
            text="Use key sk-1234567890abcdefghijklmnop in prod",
            session_id="s1",
        )

    # 3. 3-session confirmation gate + CoReMem AST anchor
    mod_file = repo_a / "calc.py"
    mod_file.write_text(
        "def compute_total(x: int) -> int:\n    return x * 2\n", encoding="utf-8", newline="\n"
    )
    sym_sha = compute_symbol_sha256(mod_file, "compute_total")
    assert sym_sha is not None
    anchor = AstAnchor(file_rel="calc.py", symbol_name="compute_total", symbol_sha256=sym_sha)

    r1 = store.stage_candidate(
        slug="calc-rule", text="Keep compute_total pure", session_id="s1", ast_anchors=[anchor]
    )
    assert r1.status == "candidate"
    r2 = store.stage_candidate(
        slug="calc-rule", text="Keep compute_total pure", session_id="s2", ast_anchors=[anchor]
    )
    assert r2.status == "candidate"
    r3 = store.stage_candidate(
        slug="calc-rule", text="Keep compute_total pure", session_id="s3", ast_anchors=[anchor]
    )
    assert r3.status == "confirmed"
    assert len(store.get_injectable_lessons()) == 1

    # 4. CoReMem AST anchor invalidation when anchored symbol changes
    mod_file.write_text(
        "def compute_total(x: int) -> int:\n    return x * 99\n", encoding="utf-8", newline="\n"
    )
    stale_ids = store.verify_ast_anchors()
    assert r3.id in stale_ids
    assert store.get_injectable_lessons() == []

    # 5. Dead-Weight detection & demotion (10 injections, 0 citations -> dormant)
    dw = store.stage_candidate(slug="noisy-rule", text="Always prefer foo", session_id="s1")
    store.approve_lesson(dw.id)
    for _ in range(10):
        store.record_usage(dw.id, "injected")
    dead = store.find_dead_weight(window_days=30, min_injections=10)
    assert any(d.item_id == dw.id and d.injections == 10 for d in dead)
    demoted = store.demote_dead_weight(window_days=30, min_injections=10)
    assert dw.id in demoted
    dormant_list = store.list_lessons(status="dormant")
    assert any(item.id == dw.id for item in dormant_list)

    # 6. Brain profile persistence
    brain = BrainStore(brain_root)
    save_brain_profile(brain, "economical")
    loaded_prof = load_brain_profile(brain)
    assert loaded_prof.profile == "economical"
    assert loaded_prof.passage_budget_tokens == 500


def test_memory_auditor_contradictions_duplicates_broken_links_and_strict_read_error(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    (brain.root / "Rules.md").write_text(
        "# Rules\n\n"
        "- Auth middleware verified and active.\n"
        "- Auth middleware failed and broken.\n"
        "- Payment gateway \u00e7al\u0131\u015f\u0131yor.\n"
        "- Payment gateway bozuk.\n"
        "- Always enforce strict UTF-8 encoding across all files.\n"
        "- Always enforce strict UTF-8 encoding across all project files.\n"
        "- See [[NonExistentNote]] and [missing](docs/missing.md).\n"
        "```markdown\n"
        "[[IgnoredInsideCodeBlock]] and [ignored](no/such/file.md)\n"
        "```\n",
        encoding="utf-8",
        newline="\n",
    )

    report = audit_brain_memory(repo, brain, strict=True)
    kinds = {f.kind for f in report.findings}
    assert "status_contradiction" in kinds
    assert "near_duplicate" in kinds
    assert "broken_reference" in kinds
    assert not report.healthy
    # Code block links MUST be ignored
    assert not any("IgnoredInsideCodeBlock" in f.detail for f in report.findings)

    # strict=True read error on invalid UTF-8 bytes
    (brain.root / "Threads.md").write_bytes(b"\xff\xfe\xfd invalid utf8")
    strict_rep = audit_brain_memory(repo, brain, strict=True)
    assert any(f.kind == "read_error" for f in strict_rep.findings)
    assert not strict_rep.healthy


def test_checkpoint_idempotency_crlf_readback_and_brain_selftest_regression(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()

    # Seed Last-Session.md with CRLF endings
    last_path = brain.root / "Last-Session.md"
    last_path.write_bytes(b"# Last Session\r\n\r\nInitial line.\r\n")

    res1 = run_session_checkpoint(
        brain=brain,
        session_id="sess-01",
        summary="Completed V8-P2 Brain Mastery",
        open_threads=["Wire V8-P3 streaming watchdog"],
    )
    assert not res1.idempotent_noop
    assert res1.revision == 1
    raw_bytes = last_path.read_bytes()
    assert b"\r\n" in raw_bytes
    assert (
        sha256_hex(raw_bytes.decode("utf-8"))
        or res1.last_session_sha256 == hashlib.sha256(raw_bytes).hexdigest()
    )

    # Exact duplicate call -> idempotent no-op, still only 1 card!
    res2 = run_session_checkpoint(
        brain=brain,
        session_id="sess-01",
        summary="Completed V8-P2 Brain Mastery",
        open_threads=["Wire V8-P3 streaming watchdog"],
    )
    assert res2.idempotent_noop
    assert last_path.read_text(encoding="utf-8").count("gladron:session-card") == 2  # open + close tag once

    # Brain self-test: golden hit + negative control abstention + regression diff
    (brain.root / "DECISIONS.md").write_text(
        "# Decisions\n\n## Architecture\nGladron V8 uses ReFold K=8 for prefix cache purity.\n",
        encoding="utf-8",
        newline="\n",
    )
    cases = [
        BrainSelfTestCase(
            case_id="pos_refold",
            query="ReFold prefix cache",
            expect_hit=True,
            expected_substring="ReFold K=8",
        ),
        BrainSelfTestCase(case_id="neg_ack", query="tamam", expect_hit=False, is_negative_control=True),
        BrainSelfTestCase(
            case_id="neg_noise", query="xyzzy_unrelated_98765", expect_hit=False, is_negative_control=True
        ),
    ]
    st1 = run_brain_selftest(brain=brain, repo_root=repo, cases=cases, persist_baseline=True)
    assert st1.passed
    assert st1.controls_missed == 0
    assert st1.regressed == []

    # Remove golden note -> second run detects regression!
    (brain.root / "DECISIONS.md").unlink()
    st2 = run_brain_selftest(brain=brain, repo_root=repo, cases=cases, persist_baseline=False)
    assert not st2.passed
    assert "pos_refold" in st2.regressed
