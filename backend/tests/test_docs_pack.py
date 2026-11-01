"""Tests for TechLock docs pack, pitfall caching, context section provider, and prompt rendering."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Final

import pytest
from sqlalchemy.orm import Session, sessionmaker

from app.core.errors import NotFoundError
from app.core.types import Section
from app.db.base import Base
from app.db.models_core import Module, Project
from app.db.session import make_engine, make_session_factory
from app.memory.context_builder import ContextBuilder, ContextRequest
from app.techintel.docs_pack import (
    TECH_LOCK_RULE,
    DocsCache,
    Pitfall,
    TechLockProvider,
    render_tech_lock_text,
    tech_lock_mirror_text,
)
from app.techintel.research import Fact
from app.techintel.tech_lock import Component, Source, TechLock, WindowsInfo

TEST_PID: Final[str] = "1234567890abcdef1234567890abcdef"


@pytest.fixture
def db_session_factory() -> Iterator[sessionmaker[Session]]:
    """Provide clean in-memory database engine and session factory."""
    engine = make_engine()
    Base.metadata.create_all(engine)
    factory = make_session_factory(engine)
    try:
        yield factory
    finally:
        engine.dispose()


def _make_component(
    cid: str,
    *,
    pinned: str | None = "1.0.0",
    released_at: str | None = "2026-01-01T00:00:00Z",
    status: str = "CURRENT",
    decision: str = "standard dependency",
) -> Component:
    return Component(
        id=cid,
        kind="python-package" if cid not in {"python", "node"} else "runtime",
        pinned=pinned,
        pinned_released_at=released_at,
        latest_stable=pinned,
        latest_released_at=released_at,
        status=status,
        eol_date=None,
        vulns=[],
        license="MIT",
        windows=WindowsInfo(binary_artifact=True, native_build_required=False),
        rejected_newer=[],
        sources=[Source(url="https://pypi.org/test", retrieved_at="2026-01-01T00:00:00Z", sha256="abc")],
        decision=decision,
        adr=None,
    )


class _FakeProvider:
    """Simple test provider with configurable priority and text."""

    name: str
    priority: int

    def __init__(self, name: str, priority: int, text: str, truncatable: bool = True) -> None:
        self.name = name
        self.priority = priority
        self._text = text
        self._truncatable = truncatable

    def render(self, request: ContextRequest) -> Section | None:
        return Section(
            name=self.name,
            priority=self.priority,
            text=self._text,
            truncatable=self._truncatable,
        )


def test_render_tech_lock_text_golden() -> None:
    """Verify deterministic render golden for a 4-component lock with DEPRECATED and missing items."""
    lock = TechLock(
        schema_=1,
        generated_at="2026-11-01T00:00:00Z",
        policy_sha256="fake-policy-sha",
        components=[
            _make_component(
                "fastapi",
                pinned="0.115.0",
                released_at="2026-01-15T12:00:00Z",
                status="CURRENT",
                decision="FastAPI framework",
            ),
            _make_component(
                "requests",
                pinned="2.31.0",
                released_at="2025-05-20T08:00:00Z",
                status="DEPRECATED",
                decision="migrate to httpx",
            ),
            _make_component(
                "pydantic",
                pinned="2.9.0",
                released_at="2026-02-01T10:00:00Z",
                status="CURRENT",
                decision="core data validation",
            ),
            _make_component(
                "python",
                pinned="3.11.9",
                released_at="2024-04-02T00:00:00Z",
                status="CURRENT",
                decision="project runtime",
            ),
        ],
    )

    pitfalls: dict[str, list[Pitfall]] = {
        "fastapi": [
            Pitfall(
                component_id="fastapi",
                text="Use lifespan handlers instead of on_event",
                source_url="https://fastapi.tiangolo.com/lifespan",
                retrieved_at="2026-03-01T00:00:00Z",
            )
        ]
    }

    requested_ids = ["fastapi", "requests", "pydantic", "ghost-pkg"]
    rendered = render_tech_lock_text(lock, requested_ids, pitfalls)

    expected = (
        "Pinned versions (from tech-lock.json, generated 2026-11-01T00:00:00Z):\n"
        "- fastapi==0.115.0 (released 2026-01-15, status CURRENT)\n"
        "  - pitfall: Use lifespan handlers instead of on_event [source: https://fastapi.tiangolo.com/lifespan]\n"
        "- requests==2.31.0 (released 2025-05-20, status DEPRECATED)\n"
        "  ! DEPRECATED: migrate to httpx\n"
        "- pydantic==2.9.0 (released 2026-02-01, status CURRENT)\n"
        "Not in the lock (request via gladron_propose_dependency): ghost-pkg\n"
        "Use only these versions and APIs. Do not assume a newer or older API from memory. "
        "Propose any other dependency through gladron_propose_dependency."
    )

    assert rendered == expected


def test_pitfalls_limited_to_max() -> None:
    """Verify pitfalls are capped per component with proper source attribution."""
    lock = TechLock(
        schema_=1,
        generated_at="2026-11-01T00:00:00Z",
        policy_sha256="fake-policy-sha",
        components=[_make_component("fastapi", pinned="0.115.0")],
    )

    five_pitfalls = [
        Pitfall(
            component_id="fastapi",
            text=f"Breaking change or pitfall {idx}",
            source_url=f"https://example.com/item/{idx}",
            retrieved_at="2026-01-01T00:00:00Z",
        )
        for idx in range(1, 6)
    ]

    pitfalls = {"fastapi": five_pitfalls}

    # Default limit is 3
    rendered_default = render_tech_lock_text(lock, ["fastapi"], pitfalls)
    assert "Breaking change or pitfall 1" in rendered_default
    assert "Breaking change or pitfall 2" in rendered_default
    assert "Breaking change or pitfall 3" in rendered_default
    assert "Breaking change or pitfall 4" not in rendered_default
    assert "Breaking change or pitfall 5" not in rendered_default
    expected_pitfall = "  - pitfall: Breaking change or pitfall 1 [source: https://example.com/item/1]"
    assert expected_pitfall in rendered_default

    # Custom limit of 2
    rendered_two = render_tech_lock_text(lock, ["fastapi"], pitfalls, max_pitfalls_per_component=2)
    assert "Breaking change or pitfall 1" in rendered_two
    assert "Breaking change or pitfall 2" in rendered_two
    assert "Breaking change or pitfall 3" not in rendered_two


def test_docs_cache_lifecycle_size_cap_and_corruption(tmp_path: Path) -> None:
    """Verify DocsCache persists verified facts, caps file at 16 KB, and tolerates corrupt/missing data."""
    cache = DocsCache(tmp_path / "cache_dir")

    # 1. Saves only verified facts
    mixed_facts = [
        Fact(
            claim="Verified note 1",
            source_url="https://docs.example.com/1",
            retrieved_at="2026-01-01T00:00:00Z",
            quote="Quote 1",
            verified=True,
        ),
        Fact(
            claim="Unverified note",
            source_url="https://docs.example.com/2",
            retrieved_at="2026-01-01T00:00:00Z",
            quote="Quote 2",
            verified=False,
        ),
        Fact(
            claim="Verified note 2",
            source_url="https://docs.example.com/3",
            retrieved_at="2026-01-01T00:00:00Z",
            quote="Quote 3",
            verified=True,
        ),
    ]

    saved_path = cache.save("pkg_a", mixed_facts)
    assert saved_path.is_file()

    loaded = cache.load("pkg_a")
    assert len(loaded) == 2
    assert [p.text for p in loaded] == ["Verified note 1", "Verified note 2"]
    assert loaded[0].source_url == "https://docs.example.com/1"
    assert loaded[0].retrieved_at == "2026-01-01T00:00:00Z"
    assert loaded[0].component_id == "pkg_a"

    # 2. Size cap <= 16 KB (16 * 1024 bytes)
    huge_facts = [
        Fact(
            claim=f"Very long explanation chunk {i}: " + ("x" * 2000),
            source_url=f"https://docs.example.com/huge/{i}",
            retrieved_at="2026-01-01T00:00:00Z",
            quote=f"Quote chunk {i}",
            verified=True,
        )
        for i in range(25)
    ]

    huge_path = cache.save("huge_pkg", huge_facts)
    assert huge_path.stat().st_size <= 16 * 1024
    loaded_huge = cache.load("huge_pkg")
    assert 0 < len(loaded_huge) < 25

    # 3. Corrupt file returns []
    corrupt_file = tmp_path / "cache_dir" / "corrupt_pkg.json"
    corrupt_file.write_text("{not valid json syntax", encoding="utf-8")
    assert cache.load("corrupt_pkg") == []

    not_a_list_file = tmp_path / "cache_dir" / "dict_pkg.json"
    not_a_list_file.write_text('{"error": "not a list"}', encoding="utf-8")
    assert cache.load("dict_pkg") == []

    # 4. Missing file returns []
    assert cache.load("nonexistent_pkg") == []


def test_tech_lock_mirror_text() -> None:
    """Verify mirror text sorting, unpinned filtering, max_components capping, and rule suffix."""
    lock = TechLock(
        schema_=1,
        generated_at="2026-11-01T00:00:00Z",
        policy_sha256="fake-policy-sha",
        components=[
            _make_component("gamma", pinned="3.0.0"),
            _make_component("alpha", pinned="1.0.0"),
            _make_component("epsilon", pinned="5.0.0"),
            _make_component("beta", pinned="2.0.0"),
            _make_component("delta", pinned="4.0.0"),
            _make_component("unpinned_tool", pinned=None),
        ],
    )

    # Capped at 3 components
    mirror_capped = tech_lock_mirror_text(lock, max_components=3)
    prefix = "Pinned versions (see tech-lock.json): "
    expected_top = f"{prefix}alpha==1.0.0, beta==2.0.0, delta==4.0.0"
    assert mirror_capped.startswith(expected_top)
    assert mirror_capped.endswith(f"\n{TECH_LOCK_RULE}")

    # All pinned components included in sorted order
    mirror_all = tech_lock_mirror_text(lock, max_components=10)
    expected_all_top = f"{prefix}alpha==1.0.0, beta==2.0.0, delta==4.0.0, epsilon==5.0.0, gamma==3.0.0"
    assert mirror_all.startswith(expected_all_top)
    assert "unpinned_tool" not in mirror_all


def test_rule_sentence_verbatim_in_both() -> None:
    """Verify rule sentence is present verbatim in both render_tech_lock_text and mirror_text."""
    lock = TechLock(
        schema_=1,
        generated_at="2026-11-01T00:00:00Z",
        policy_sha256="fake-policy-sha",
        components=[_make_component("fastapi", pinned="0.115.0")],
    )

    assert (
        TECH_LOCK_RULE
        == "Use only these versions and APIs. Do not assume a newer or older API from memory. "
        "Propose any other dependency through gladron_propose_dependency."
    )

    rendered = render_tech_lock_text(lock, ["fastapi"], {})
    assert TECH_LOCK_RULE in rendered
    assert rendered.endswith(TECH_LOCK_RULE)

    mirror = tech_lock_mirror_text(lock)
    assert TECH_LOCK_RULE in mirror
    assert mirror.endswith(TECH_LOCK_RULE)


def test_tech_lock_provider_render(db_session_factory: sessionmaker[Session], tmp_path: Path) -> None:
    """Verify TechLockProvider respects module dependencies, runtimes, and handles missing states."""
    # Seed DB with project and module
    with db_session_factory() as session:
        proj = Project(
            id=TEST_PID,
            name="Test Project",
            target_repo_path=str(tmp_path / "repo"),
        )
        mod = Module(
            id="mod_core",
            project_id=TEST_PID,
            order_index=1,
            title="Core Module",
            allowed_dependencies=["fastapi", "pydantic"],
        )
        session.add(proj)
        session.add(mod)
        session.commit()

    lock = TechLock(
        schema_=1,
        generated_at="2026-11-01T00:00:00Z",
        policy_sha256="fake-policy-sha",
        components=[
            _make_component("fastapi", pinned="0.115.0"),
            _make_component("pydantic", pinned="2.9.0"),
            _make_component("requests", pinned="2.31.0"),
            _make_component("python", pinned="3.11.9"),
            _make_component("node", pinned="20.18.0"),
        ],
    )

    cache = DocsCache(tmp_path / "docs_cache")
    cache.save(
        "fastapi",
        [
            Fact(
                claim="FastAPI requires lifespan",
                source_url="https://fastapi.tiangolo.com",
                retrieved_at="2026-01-01T00:00:00Z",
                quote="lifespan handlers",
                verified=True,
            )
        ],
    )

    provider = TechLockProvider(
        session_factory=db_session_factory,
        lock_loader=lambda pid: lock,
        docs_cache_for=lambda pid: cache,
    )

    # 1. Missing lock returns None
    provider_no_lock = TechLockProvider(
        session_factory=db_session_factory,
        lock_loader=lambda pid: None,
        docs_cache_for=lambda pid: cache,
    )
    req_no_lock = ContextRequest(project_id=TEST_PID, module_id="mod_core", purpose="build")
    assert provider_no_lock.render(req_no_lock) is None

    # 2. Missing module raises NotFoundError
    req_missing_mod = ContextRequest(project_id=TEST_PID, module_id="missing_mod", purpose="build")
    with pytest.raises(NotFoundError, match="not found"):
        provider.render(req_missing_mod)

    # 3. Module request: allowed_dependencies + runtimes included, other packages omitted
    req_mod = ContextRequest(project_id=TEST_PID, module_id="mod_core", purpose="build")
    sec = provider.render(req_mod)
    assert sec is not None
    assert sec.name == "TECH_LOCK"
    assert sec.priority == 30
    assert sec.truncatable is True

    assert "- fastapi==" in sec.text
    assert "- pydantic==" in sec.text
    assert "- python==" in sec.text
    assert "- node==" in sec.text
    assert "- requests==" not in sec.text
    assert "FastAPI requires lifespan" in sec.text

    # 4. No module_id: includes all components in lock
    req_global = ContextRequest(project_id=TEST_PID, module_id=None, purpose="build")
    sec_global = provider.render(req_global)
    assert sec_global is not None
    assert "- fastapi==" in sec_global.text
    assert "- pydantic==" in sec_global.text
    assert "- requests==" in sec_global.text
    assert "- python==" in sec_global.text
    assert "- node==" in sec_global.text


def test_tech_lock_provider_context_builder_truncation(
    db_session_factory: sessionmaker[Session],
    tmp_path: Path,
) -> None:
    """Verify TechLockProvider in ContextBuilder (priority 30) truncates after higher priority items."""
    lock = TechLock(
        schema_=1,
        generated_at="2026-11-01T00:00:00Z",
        policy_sha256="fake-policy-sha",
        components=[
            _make_component("fastapi", pinned="0.115.0"),
            _make_component("pydantic", pinned="2.9.0"),
        ],
    )
    cache = DocsCache(tmp_path / "cache_builder")

    lock_provider = TechLockProvider(
        session_factory=db_session_factory,
        lock_loader=lambda pid: lock,
        docs_cache_for=lambda pid: cache,
    )

    # Create large higher priority sections (80, 70, 60)
    large_block_1 = ("Interface skeleton signature line.\n" * 40).strip()
    large_block_2 = ("Thread summary progress line.\n" * 40).strip()
    large_block_3 = ("Code map dependency line.\n" * 40).strip()

    p_skeleton = _FakeProvider("INTERFACE_SKELETON", 80, large_block_1)
    p_thread = _FakeProvider("THREAD_SUMMARY", 70, large_block_2)
    p_codemap = _FakeProvider("CODE_MAP", 60, large_block_3)

    builder = ContextBuilder([p_skeleton, p_thread, p_codemap, lock_provider])
    assert builder.provider_names == ("INTERFACE_SKELETON", "THREAD_SUMMARY", "CODE_MAP", "TECH_LOCK")

    # With a tight budget (~220 tokens), priority 80, 70, 60 are truncated or dropped before
    # priority 30 (TECH_LOCK)
    req = ContextRequest(
        project_id=TEST_PID,
        module_id=None,
        purpose="build",
        budget_tokens=220,
    )
    ctx = builder.build(req)

    rep_map = {rep.name: rep for rep in ctx.sections}

    # Verify that higher priority sections (80, 70, 60) are dropped or truncated
    assert rep_map["INTERFACE_SKELETON"].dropped or rep_map["INTERFACE_SKELETON"].truncated
    assert rep_map["THREAD_SUMMARY"].dropped or rep_map["THREAD_SUMMARY"].truncated
    assert rep_map["CODE_MAP"].dropped or rep_map["CODE_MAP"].truncated

    # TECH_LOCK (priority 30) survived without being dropped
    assert not rep_map["TECH_LOCK"].dropped
