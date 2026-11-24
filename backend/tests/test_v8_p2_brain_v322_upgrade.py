"""Comprehensive offline tests for Brain V3.22.0 upgrade and live end-to-end wiring."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.memory import build_memory_router
from app.core.auth import TokenAuth
from app.core.config import Settings
from app.core.enums import RunState
from app.core.errors import ValidationFailure
from app.core.redactor import Redactor
from app.core.task_loop import compile_surgical_task_prompt
from app.db import models_core
from app.db.base import Base
from app.db.session import make_engine, make_session_factory, session_scope
from app.main import create_app
from app.memory.adr import AdrService
from app.memory.brain_hygiene import (
    LATEST_RULES_MARKER,
    check_brain_hygiene_notices,
    count_omitted_pinned_rules,
    diff_rule_lines,
    is_pinned_rule_line,
    prune_brain_files,
)
from app.memory.brain_store import BrainStore
from app.memory.checkpoint import (
    list_session_writes,
    plan_session_undo,
    run_session_checkpoint,
)
from app.memory.context_builder import (
    BatchCompactionPolicy,
    ContextBuilder,
    lint_zone_a_prefix,
)
from app.memory.hook_engine import detect_correction
from app.memory.lesson_store import (
    AstAnchor,
    LessonStore,
    SecretInLessonError,
    compute_symbol_sha256,
    confirmation_code,
)
from app.memory.memory_audit import audit_brain_memory, parse_iso_datetime_safe
from app.memory.passage_retriever import (
    PASSAGE_INDEX_DB,
    PassageRetriever,
    is_private_or_untrusted_note,
)
from app.memory.proposals import ProposalService
from app.memory.recap import generate_brain_recap

PROJECT_ID = "abcdef0123456789abcdef0123456789"


def test_v322_secret_redactor_providers_backticks_xml_curl_turkish_and_cf() -> None:
    red = Redactor()
    groq = "gsk_" + "A" * 52
    xai = "xai-" + "B" * 80
    nvidia = "nvapi-" + "C" * 64
    supa = "sbp_" + "a" * 40
    oauth = "ya29.abcdef1234567890"
    assert "[REDACTED]" in red.redact(f"groq={groq}")
    assert "[REDACTED]" in red.redact(f"xai={xai}")
    assert "[REDACTED]" in red.redact(f"nvidia={nvidia}")
    assert "[REDACTED]" in red.redact(f"supa={supa}")
    assert "[REDACTED]" in red.redact(f"oauth={oauth}")

    # Azure SAS sig= preserves surrounding URL
    sas = "https://acct.blob.core.windows.net/c/f?sv=2022&sig=AbCdEfGhIjKlMnOpQrStUvWx#frag"
    red_sas = red.redact(sas)
    assert "sv=2022&sig=[REDACTED]#frag" in red_sas

    # Backtick secret masked, ALL-CAPS env var preserved
    assert "[REDACTED]" in red.redact("token: `Xy7kL9amN2pQ4zR8`")
    assert "OPENAI_API_KEY" in red.redact("API key: `OPENAI_API_KEY` okunur")

    # Turkish labels masked, status sentence preserved
    assert "[REDACTED]" in red.redact("parola: SuperGizliParola123")
    assert "Şifre: değiştirilmedi." in red.redact("Şifre: değiştirilmedi.")

    # XML & curl -u after quoted secret on same line
    assert "[REDACTED]" in red.redact("<password>SuperSecret99</password>")
    curl_line = 'token="Xy7kL9amN2pQ4zR8" && curl -u admin:MySecretPass99 https://example.com'
    red_curl = red.redact(curl_line)
    assert "MySecretPass99" not in red_curl
    assert "Xy7kL9amN2pQ4zR8" not in red_curl

    # Zero-width Cf evasion defense
    evasion = "gsk_" + "\u200b" + "A" * 52
    assert red.has_high_confidence_secret(evasion)
    assert "[REDACTED]" in red.redact(evasion)


def test_v322_brain_store_bom_and_nul_guard(tmp_path: Path) -> None:
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    p = brain.root / "Journal.md"
    p.write_bytes(b"\xef\xbb\xbf# Journal\nHello BOM\n")
    assert brain.read_text("Journal.md").startswith("# Journal")
    with pytest.raises(ValidationFailure):
        brain.write_text("Journal.md", "bad\x00nul")


def test_v322_passage_retriever_privacy_bom_balanced_also_and_incremental(tmp_path: Path) -> None:
    root = tmp_path / "brain"
    root.mkdir()
    # BOM + catenated ID matching
    (root / "DECISIONS.md").write_text(
        "\ufeff# Decisions\n\n## ADR-0007\nAuth policy uses ADR-0007 and boiler service.\n",
        encoding="utf-8",
        newline="\n",
    )
    (root / "GUIDE.md").write_text(
        "# Guide\n\n## Kombi\nKombi bakimi yilda bir yapilir.\n",
        encoding="utf-8",
        newline="\n",
    )
    # Private aliases MUST all be excluded fail-closed
    for fname, fm in (
        ("priv1.md", "---\nVisibility: private\n---\nADR-0007 secret1\n"),
        ("priv2.md", "---\nprivate: true\nvisibility: public\n---\nADR-0007 secret2\n"),
        ("priv3.md", "---\ngizli: evet\n---\nADR-0007 secret3\n"),
        ("priv4.md", "---\ntags: [work, private]\n---\nADR-0007 secret4\n"),
    ):
        (root / fname).write_text(fm, encoding="utf-8", newline="\n")
        assert is_private_or_untrusted_note(fm)

    ret = PassageRetriever(root / PASSAGE_INDEX_DB, [root])
    reindexed, removed = ret.ensure_fresh_index()
    assert reindexed == 2
    assert removed == 0
    # Warm no-op
    assert ret.ensure_fresh_index() == (0, 0)

    # Catenated ID search ("adr0007") + Turkish filler stripping + URL noise stripping
    res = ret.retrieve("https://example.com/path adr0007 hakkinda ne biliyoruz?", strip_fillers=True)
    assert len(res.passages) >= 1
    assert all("priv" not in p.source_path for p in res.passages)

    # Bilingual --also merge + balanced share
    res_also = ret.retrieve(
        "kombi bakimi",
        also_queries=["boiler service"],
        share="balanced",
        max_passages=4,
    )
    srcs = {p.source_path for p in res_also.passages}
    assert "GUIDE.md" in srcs
    assert "DECISIONS.md" in srcs

    # Abstain coverage gate
    res_abs = ret.retrieve("adr0007 nonexistent_xyz_1 nonexistent_xyz_2", abstain_coverage=0.9)
    assert res_abs.passages == []
    assert res_abs.skipped_reason == "low_coverage"


def test_v322_hygiene_pinning_latest_order_and_rule_diff(tmp_path: Path) -> None:
    assert is_pinned_rule_line("- Keep this rule <!-- beyin:pin -->")
    assert not is_pinned_rule_line("- Example `<!-- beyin:pin -->` in inline code")
    assert not is_pinned_rule_line("- In fence <!-- beyin:pin -->", inside_fence=True)

    # Pin marker passes CacheLint cleanly
    lint_rep = lint_zone_a_prefix("## Active rules\n- Keep pure <!-- beyin:pin -->\n")
    assert lint_rep.ok

    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    rules_lines = [LATEST_RULES_MARKER, "# Rules", ""]
    rules_lines.append("- CRITICAL PINNED INVARIANT <!-- beyin:pin -->")
    rules_lines.extend(
        f"- Filler rule number {i} with enough words to exceed the 400 token cap easily."
        for i in range(55)
    )
    rules_lines.append("- NEWEST RULE AT TAIL")
    (brain.root / "Rules.md").write_text("\n".join(rules_lines) + "\n", encoding="utf-8")

    notices = check_brain_hygiene_notices(brain)
    assert any("Rules.md exceeds cap" in n for n in notices)
    prune_brain_files(brain)
    pruned = brain.read_text("Rules.md")
    assert "CRITICAL PINNED INVARIANT" in pruned
    assert "NEWEST RULE AT TAIL" in pruned
    assert count_omitted_pinned_rules("- A <!-- beyin:pin -->\n", 400) == 0

    diff = diff_rule_lines(
        "- old secret gsk_" + "A" * 52,
        "- new safe rule",
    )
    assert any("+ - new safe rule" in d for d in diff)
    assert not any("gsk_" + "A" * 52 in d for d in diff)


def test_v322_checkpoint_multi_session_open_threads_dry_run_and_write_log(tmp_path: Path) -> None:
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    (brain.root / "Threads.md").write_text(
        "# Threads\n\n## Open issues\n\n## Closed Threads\n- Old closed item\n",
        encoding="utf-8",
        newline="\n",
    )

    # Dry run writes nothing
    dry = run_session_checkpoint(
        brain=brain,
        session_id="s1",
        summary="Dry run summary",
        open_threads=["Dry thread"],
        dry_run=True,
    )
    assert dry.dry_run
    assert list_session_writes(brain) == []

    # Concurrent sessions s1 and s2 preserve BOTH cards!
    r1 = run_session_checkpoint(
        brain=brain,
        session_id="s1",
        summary="Session 1 work",
        open_threads=["Finish API"],
        owner="chat",
    )
    r2 = run_session_checkpoint(
        brain=brain,
        session_id="s2",
        summary="Session 2 work",
        open_threads=["Finish UI"],
        owner="chat",
    )
    assert not r1.idempotent_noop and not r2.idempotent_noop
    last_txt = brain.read_text("Last-Session.md")
    assert "Session 1 work" in last_txt
    assert "Session 2 work" in last_txt

    # Open threads inserted ABOVE ## Closed Threads
    threads_txt = brain.read_text("Threads.md")
    assert threads_txt.index("Finish API") < threads_txt.index("## Closed Threads")

    # Session write log + read-only undo plan
    writes = list_session_writes(brain, session_id="s1")
    assert len(writes) >= 2
    undo = plan_session_undo(brain, "s1")
    assert any(it.rel_path == "Last-Session.md" for it in undo.items)


def test_v322_memory_audit_linked_pairs_comments_private_and_tz(tmp_path: Path) -> None:
    assert parse_iso_datetime_safe("2026-12-07T10:00:00+0300") is not None
    assert parse_iso_datetime_safe("2026-12-07T10:00:00+0360") is None

    repo = tmp_path / "repo"
    repo.mkdir()
    brain = BrainStore(tmp_path / "brain")
    brain.scaffold()
    (brain.root / "Rules.md").write_text(
        "# Rules\n"
        "- Always enforce strict UTF-8 encoding across all backend modules.\n"
        "- See [[Core]] for invariants.\n"
        "%% [[ObsidianCommentBroken]] %%\n"
        "<!-- [[HtmlCommentBroken]] -->\n"
        "- See `[[InlineCodeBroken]]` and [[archive/old-note]].\n",
        encoding="utf-8",
    )
    (brain.root / "Core.md").write_text(
        "# Core\n- Always enforce strict UTF-8 encoding across all backend modules.\n",
        encoding="utf-8",
    )
    rep = audit_brain_memory(repo, brain, strict=True)
    assert rep.linked_pairs_skipped >= 1
    assert rep.hidden_targets_skipped >= 1
    assert not any(f.kind == "broken_reference" for f in rep.findings)
    assert not any(f.kind == "near_duplicate" for f in rep.findings)


def test_v322_hook_engine_corrections_and_opt_out() -> None:
    hit_en = detect_correction("That\u2019s wrong, use pathlib instead.")
    assert hit_en is not None and hit_en.language == "en"
    hit_tr = detect_correction("Bundan sonra her zaman utf-8 kullan.")
    assert hit_tr is not None and hit_tr.language == "tr"
    assert detect_correction("[kaydetme] Bundan sonra bunu kaydetme.") is None


def test_v322_lesson_store_citation_reject_recap_and_live_api_wiring(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    mod = repo / "app.py"
    mod.write_text("def greet() -> str:\n    return 'hi'\n", encoding="utf-8")
    brain_root = tmp_path / "brain"
    brain = BrainStore(brain_root)
    brain.scaffold()

    # LessonStore: V3.22 secret blocked, reject, confirmation_code, citations, recap
    store = LessonStore(brain.root, repo)
    with pytest.raises(SecretInLessonError):
        store.stage_candidate(slug="g", text="key gsk_" + "A" * 52, session_id="s1")

    sha = compute_symbol_sha256(mod, "greet")
    assert sha is not None
    cand = store.stage_candidate(
        slug="greet-rule",
        text="Always keep greet deterministic",
        session_id="s1",
        ast_anchors=[AstAnchor(file_rel="app.py", symbol_name="greet", symbol_sha256=sha)],
    )
    assert len(confirmation_code(cand)) == 8
    cand2 = store.stage_candidate(slug="bad-cand", text="Temporary note", session_id="s1")
    rej = store.reject_lesson(cand2.id, reason="not needed")
    assert rej is not None and rej.status == "discarded"

    store.record_usage(cand.id, "injected", detail="greet-rule")
    cited = store.record_cited_passages(
        "Following greet-rule, we keep greet deterministic.",
        [(cand.id, "greet-rule", cand.text)],
    )
    assert cand.id in cited
    u_sum = store.usage_summary()
    assert u_sum.injected == 1 and u_sum.cited == 1

    recap = generate_brain_recap(brain, repo, lesson_store=store, days=7)
    assert recap.candidate_lessons == 1
    assert recap.usage.cited == 1

    # Verify TaskLoop compile_surgical_task_prompt injects scoped rules & confirmed lessons!
    store.approve_lesson(cand.id)
    rules_dir = repo / ".agents" / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / "py-rule.md").write_text(
        '---\nglobs: ["*.py"]\n---\n- Scoped Python rule active.\n',
        encoding="utf-8",
    )
    msgs, _sha, _comp, _next, _targets, _tok = compile_surgical_task_prompt(
        repo_root=repo,
        brain=brain,
        user_prompt="Update app.py greet function",
        history=(),
        compaction_state=None,
        compaction_policy=BatchCompactionPolicy(),
    )
    tail_text = msgs[-1].content
    assert "Always keep greet deterministic" in tail_text

    # Live Memory API wiring: SAME SQLite DB (no lessons.sqlite3 subdir!) + all V3.22 endpoints
    engine = make_engine(tmp_path / "test.db")
    Base.metadata.create_all(engine)
    sf = make_session_factory(engine)
    with session_scope(sf) as sess:
        sess.add(
            models_core.Project(
                id=PROJECT_ID,
                name="Brain V322 Test",
                target_repo_path=str(repo),
                base_branch="main",
                spec_markdown="# Spec\n",
                run_state=RunState.IDLE,
                run_version=1,
                auto_pilot=False,
                settings_json={},
            )
        )

    auth = TokenAuth()
    token = auth.token
    router = build_memory_router(
        token_auth=auth,
        brain_for=lambda _pid: brain,
        proposals=ProposalService(session_factory=sf, brain_for=lambda _pid: brain),
        adrs=AdrService(session_factory=sf, brain_for=lambda _pid: brain),
        context_builder=ContextBuilder(),
        session_factory=sf,
    )
    settings = Settings()
    app = create_app(settings=settings, token_auth=auth, routers=[router])
    client = TestClient(app, base_url=f"http://127.0.0.1:{settings.api_port}")
    headers = {"Authorization": f"Bearer {token}"}

    h_resp = client.get(f"/api/projects/{PROJECT_ID}/brain/health", headers=headers)
    assert h_resp.status_code == 200
    h_data = h_resp.json()
    assert h_data["brain_version"] == "3.22.0"
    assert h_data["lessons"]["confirmed"] == 1
    assert h_data["usage"]["cited"] == 1
    assert not (brain.root / "lessons.sqlite3").exists()

    # Mutate app.py -> audit MUST detect stale_anchors from the SAME LessonStore!
    mod.write_text("def greet() -> str:\n    return 'changed'\n", encoding="utf-8")
    a_resp = client.post(f"/api/projects/{PROJECT_ID}/brain/audit", headers=headers)
    assert a_resp.status_code == 200
    assert a_resp.json()["stale_anchors"] >= 1

    # New V3.22 endpoints
    assert client.get(f"/api/projects/{PROJECT_ID}/brain/lessons", headers=headers).status_code == 200
    s_resp = client.post(
        f"/api/projects/{PROJECT_ID}/brain/search",
        headers=headers,
        json={"query": "Core invariants", "share": "balanced"},
    )
    assert s_resp.status_code == 200
    assert client.get(f"/api/projects/{PROJECT_ID}/brain/recap", headers=headers).status_code == 200
    assert client.get(f"/api/projects/{PROJECT_ID}/brain/session-writes", headers=headers).status_code == 200
