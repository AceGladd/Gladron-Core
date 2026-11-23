"""V8-P6 offline tests: DAG TaskBatcher, <4.5m CacheTTLScheduler & Orchestrator scale wiring."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from app.core.enums import ModuleStatus
from app.core.orchestrator import Orchestrator, keep_system_awake
from app.core.ports import RunServices
from app.core.task_batcher import (
    CACHE_TTL_TARGET_S,
    BatchableModule,
    CacheTTLScheduler,
    CycleError,
    TaskBatch,
    TaskBatcher,
)
from app.db.base import Base
from app.db.models_core import Module, Project
from app.db.session import make_engine, make_session_factory, session_scope


def test_task_batcher_topological_order_cycles_merging_and_large_isolation() -> None:
    batcher = TaskBatcher()

    # 1. Cycle detection raises CycleError
    cyclic = [
        BatchableModule(id="a", depends_on=["b"], allowed_paths=["src/a.py"]),
        BatchableModule(id="b", depends_on=["a"], allowed_paths=["src/b.py"]),
    ]
    with pytest.raises(CycleError):
        batcher.build_batches(cyclic)

    # 2. Cohesive 2-3 file sibling batching + topological ordering + oversized isolation
    modules = [
        BatchableModule(id="m1", allowed_paths=["app/api/a.py"], estimated_tokens=3_000),
        BatchableModule(id="m2", allowed_paths=["app/api/b.py"], estimated_tokens=3_000),
        BatchableModule(id="m_big", allowed_paths=["app/api/huge.py"], estimated_tokens=15_000),
        BatchableModule(
            id="m3",
            depends_on=["m1", "m2"],
            allowed_paths=["app/api/c.py"],
            estimated_tokens=2_500,
        ),
    ]
    batches = batcher.build_batches(modules, max_files_per_batch=3, max_batch_tokens=24_000)

    # m1 and m2 share directory & fit under cap -> merged into 1 batch
    assert any(set(b.module_ids) == {"m1", "m2"} for b in batches)
    # m_big > 12_000 tokens -> isolated in its own single-module batch
    assert any(b.module_ids == ["m_big"] for b in batches)
    # m3 depends on m1 & m2 -> MUST come after the m1/m2 batch
    idx_m12 = next(i for i, b in enumerate(batches) if "m1" in b.module_ids)
    idx_m3 = next(i for i, b in enumerate(batches) if "m3" in b.module_ids)
    assert idx_m3 > idx_m12


def test_cache_ttl_scheduler_prefers_warm_lane_under_270s_and_resets_past_ttl() -> None:
    assert CACHE_TTL_TARGET_S == 270.0
    sched = CacheTTLScheduler(ttl_seconds=270.0)
    b_cold = TaskBatch(batch_id="b_cold", module_ids=["m1"], model_id="claude", zone_a_sha256="sha_c")
    b_warm = TaskBatch(batch_id="b_warm", module_ids=["m2"], model_id="gemini", zone_a_sha256="sha_g")

    sched.record_dispatch("p1", "gemini", "sha_g", now_monotonic=100.0)
    assert sched.is_lane_warm("p1", "gemini", "sha_g", now_monotonic=250.0) is True
    picked_warm = sched.pick_next_batch("p1", [b_cold, b_warm], now_monotonic=250.0)
    assert picked_warm is not None
    assert picked_warm.batch_id == "b_warm"

    # Past 270s TTL -> warm lane resets and falls back to first ready batch
    assert sched.is_lane_warm("p1", "gemini", "sha_g", now_monotonic=400.0) is False
    picked_after = sched.pick_next_batch("p1", [b_cold, b_warm], now_monotonic=400.0)
    assert picked_after is not None
    assert picked_after.batch_id == "b_cold"


def test_orchestrator_scale_wiring_wave_hydrator_dossier_rfc_park_fallback_and_sleep(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "orch.db"
    engine = make_engine(db_path)
    Base.metadata.create_all(engine)
    sf = make_session_factory(engine)

    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "mod_a.py").write_text("def exported_fn(x: int) -> int:\n    return x + 1\n", encoding="utf-8")
    (repo / ".worktreeinclude").write_text(".env.local\n", encoding="utf-8")
    (repo / ".env.local").write_text("LOCAL_FLAG=1\n", encoding="utf-8")

    with session_scope(sf) as db:
        db.add(Project(id="p1", name="OrchDemo", target_repo_path=str(repo)))
        db.add(
            Module(
                id="m1",
                project_id="p1",
                order_index=1,
                title="Mod A",
                status=ModuleStatus.READY,
                allowed_paths=["mod_a.py"],
            )
        )
        db.add(
            Module(
                id="m2",
                project_id="p1",
                order_index=2,
                title="Mod B",
                status=ModuleStatus.READY,
                allowed_paths=["mod_b.py"],
            )
        )

    services = MagicMock(spec=RunServices)
    services.session_factory = sf
    orch = Orchestrator(services=services, halt_reporter=MagicMock())

    # 1. select_ready_wave + TaskBatcher + CacheTTLScheduler
    batch = orch.schedule_next_wave_batch("p1", max_parallel=2, model_id="gemini-4", zone_a_sha256="z1")
    assert batch is not None
    assert set(batch.module_ids) == {"m1", "m2"}

    # 2. WorktreeHydrator
    wt = tmp_path / "wt1"
    env = orch.hydrate_module_worktree(repo, wt, slot_index=1)
    assert env.slot_index == 1
    assert ".env.local" in env.copied_includes

    # 3. build_module_dossier
    dossier = orch.build_handoff_dossier(
        repo,
        module_title="Mod A",
        module_order=1,
        changed_files=["mod_a.py"],
        brain_root=tmp_path / "brain",
    )
    assert "def exported_fn" in dossier

    # 4. detect_contract_defect_rfc + park_module_and_continue
    rfc, remaining = orch.handle_verification_failure(
        "p1",
        "m1",
        worker_output="CONTRACT_DEFECT: missing field user_id on DTO",
        failed_gates=["G4_CONTRACT"],
        allow_park_and_continue=True,
    )
    assert rfc is not None and "user_id" in rfc
    assert remaining == ["m2"]

    # 5. select_cross_family_quota_fallback
    fb = orch.select_quota_fallback(
        "antigravity_cli",
        "gemini-4-argon-medium",
        [
            ("antigravity_cli", "gemini-3.8-flash-medium"),
            ("antigravity_cli", "claude-sonnet-5-5-medium"),
        ],
    )
    assert fb == ("antigravity_cli", "claude-sonnet-5-5-medium")

    # 6. prevent_system_sleep acquired AND released on normal exit and exception!
    events: list[str] = []

    class _FakeSleepCtx:
        def __enter__(self) -> bool:
            events.append("enter")
            return True

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            _ = (exc_type, exc, tb)
            events.append("exit")

    with patch("app.core.orchestrator.prevent_system_sleep", return_value=_FakeSleepCtx()):
        with orch.system_awake_session() as active:
            assert active is True
        with pytest.raises(RuntimeError), keep_system_awake():
            raise RuntimeError("boom")
    assert events == ["enter", "exit", "enter", "exit"]
