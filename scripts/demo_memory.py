"""Demonstration script for Gladron Core memory subsystem (master spec section 8)."""

from __future__ import annotations

import asyncio
from pathlib import Path
import sys
import tempfile
from typing import Final

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))

from app.core.config import ensure_data_dirs  # noqa: E402
from app.core.enums import ModuleKind, ModuleStatus, ProposalStatus  # noqa: E402
from app.db import models_core  # noqa: E402
from app.db.migrate import run_migrations  # noqa: E402
from app.db.session import make_engine, make_session_factory, session_scope  # noqa: E402
from app.memory.actor import UserActor  # noqa: E402
from app.memory.adr import AdrService  # noqa: E402
from app.memory.brain_store import make_brain_for  # noqa: E402
from app.memory.context_builder import ContextBuilder, ContextRequest  # noqa: E402
from app.memory.hook_engine import HookEngine  # noqa: E402
from app.memory.jobs import DailyFlush, KnowledgeCompiler  # noqa: E402
from app.memory.llm_protocol import DisabledLLM  # noqa: E402
from app.memory.mirror import MARKER_BEGIN, MirrorWriter  # noqa: E402
from app.memory.proposals import ProposalService  # noqa: E402
from app.memory.providers import default_providers  # noqa: E402
from app.memory.rules import RulesStore  # noqa: E402

PROJECT_ID: Final[str] = "0123456789abcdef0123456789abcdef"
MODULE_ID: Final[str] = "M2.1"


def run_demo() -> int:
    """Execute end-to-end memory demo walkthrough."""
    current_step = "setup"
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            temp_path = Path(tmp_dir)
            data_dirs = ensure_data_dirs(temp_path / "data")
            run_migrations(data_dirs.db_path)
            engine = make_engine(data_dirs.db_path)
            try:
                session_factory = make_session_factory(engine)

                repo_dir = temp_path / "sample_repo"
                repo_dir.mkdir(parents=True)
                user_text = "# Sample Project\n\nCustom user rules and project notes.\n"
                agents_file = repo_dir / "AGENTS.md"
                agents_file.write_text(user_text, encoding="utf-8")

                with session_scope(session_factory) as s:
                    p = models_core.Project(
                        id=PROJECT_ID,
                        name="Demo Project",
                        target_repo_path=str(repo_dir),
                    )
                    s.add(p)
                    m = models_core.Module(
                        id=MODULE_ID,
                        project_id=PROJECT_ID,
                        order_index=1,
                        title="Demo Module",
                        kind=ModuleKind.FEATURE,
                        status=ModuleStatus.PASSED,
                        description="Demo module description.",
                    )
                    s.add(m)

                brain_for = make_brain_for(data_dirs.projects)
                brain = brain_for(PROJECT_ID)
                proposals = ProposalService(session_factory, brain_for=brain_for)
                hooks = HookEngine(
                    session_factory=session_factory,
                    brain_for=brain_for,
                    proposals=proposals,
                )

                # Step (a): on_user_correction with origin user_chat -> proposal_created
                current_step = "a"
                print("Step (a): on_user_correction with origin user_chat")
                out_a = hooks.on_user_correction(
                    PROJECT_ID,
                    "Never use print for logging",
                    origin="user_chat",
                    source_event="demo_chat",
                )
                if out_a.status != "proposal_created" or out_a.proposal_id is None:
                    raise RuntimeError(f"Expected proposal_created, got {out_a.status}")

                # Step (b): the same text with origin handoff -> ignored
                current_step = "b"
                print("Step (b): on_user_correction with origin handoff")
                out_b = hooks.on_user_correction(
                    PROJECT_ID,
                    "Never use print for logging",
                    origin="handoff",
                    source_event="demo_chat",
                )
                if out_b.status != "ignored":
                    raise RuntimeError(f"Expected ignored, got {out_b.status}")

                # Step (c): ProposalService.approve with UserActor -> rule R-001
                current_step = "c"
                print("Step (c): ProposalService.approve")
                actor = UserActor(name="demo-user", channel="cli")
                view_c = proposals.approve(out_a.proposal_id, actor=actor)
                if view_c.status != ProposalStatus.APPROVED:
                    raise RuntimeError(f"Expected APPROVED proposal, got {view_c.status}")
                rules_store = RulesStore(brain)
                rules = rules_store.list_active()
                if len(rules) != 1 or rules[0].rule_id != "R-001":
                    raise RuntimeError(f"Expected rule R-001, got {rules}")

                # Step (d): compile a context for the module with default providers
                current_step = "d"
                print("Step (d): compile context for module")
                adrs = AdrService(session_factory, brain_for=brain_for)
                providers = default_providers(
                    brain_for=brain_for,
                    adrs=adrs,
                    session_factory=session_factory,
                    protected_paths=lambda mid: (),
                )
                builder = ContextBuilder(providers)
                req = ContextRequest(
                    project_id=PROJECT_ID,
                    module_id=MODULE_ID,
                    purpose="demo",
                    budget_tokens=24000,
                )
                built = builder.build(req)
                if "R-001" not in built.text:
                    raise RuntimeError("Expected R-001 text inside compiled context")

                # Step (e): write mirror block into sample AGENTS.md and assert user text is unchanged
                current_step = "e"
                print("Step (e): write mirror block into AGENTS.md")
                writer = MirrorWriter(
                    repo_for=lambda pid: repo_dir,
                    brain_for=brain_for,
                )
                inputs = writer.build_inputs(PROJECT_ID)
                writer.write(PROJECT_ID, inputs)
                agents_after = agents_file.read_text(encoding="utf-8")
                if user_text not in agents_after:
                    raise RuntimeError("User text was modified in AGENTS.md")
                if MARKER_BEGIN not in agents_after:
                    raise RuntimeError("Generated rules block missing from AGENTS.md")

                # Step (f): on_module_end regenerates Last-Session.md/Threads.md
                current_step = "f"
                print("Step (f): on_module_end regenerates Last-Session.md and Threads.md")
                hooks.on_module_end(PROJECT_ID, MODULE_ID)
                if not brain.exists("Last-Session.md") or not brain.exists("Threads.md"):
                    raise RuntimeError("Expected Last-Session.md and Threads.md to exist in brain")

                # Step (g): run flush and compile with fake LLM disabled
                current_step = "g"
                print("Step (g): run flush and compile with disabled LLM")
                disabled_llm = DisabledLLM()
                flush_job = DailyFlush(
                    session_factory=session_factory,
                    brain_for=brain_for,
                    llm=disabled_llm,
                )
                res_flush = asyncio.run(flush_job.run(PROJECT_ID))
                if res_flush.status not in ("written", "busy"):
                    raise RuntimeError(f"Expected written or busy flush, got {res_flush.status}")

                compile_job = KnowledgeCompiler(
                    session_factory=session_factory,
                    brain_for=brain_for,
                    llm=disabled_llm,
                )
                res_compile = asyncio.run(compile_job.run(PROJECT_ID, force=True))
                if res_compile.status != "compiled" or res_compile.llm not in (
                    "skipped",
                    "failed",
                ):
                    raise RuntimeError(f"Expected compiled status, got {res_compile}")
            finally:
                engine.dispose()

        print("DEMO OK")
        return 0
    except Exception as exc:
        print(f"DEMO FAILED: {current_step} ({type(exc).__name__}: {exc})")
        return 1


if __name__ == "__main__":
    raise SystemExit(run_demo())
