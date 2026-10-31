"""Demo script exercising the gladron_core Code Intelligence Engine."""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from collections.abc import Mapping
from pathlib import Path

# Ensure backend package is in python path
backend_dir = Path(__file__).resolve().parent.parent / "backend"
if str(backend_dir) not in sys.path:
    sys.path.insert(0, str(backend_dir))

from app.codemap.blast_radius import Hunk, compute_blast_radius, plan_regression  # noqa: E402
from app.codemap.builtin_python import BuiltinAstProvider  # noqa: E402
from app.codemap.fitness import ArchitectureRules, Layer, run_fitness  # noqa: E402
from app.codemap.freshness import MapManager, publish_worker_map  # noqa: E402
from app.codemap.graphify_provider import GraphifyProvider, load_facts  # noqa: E402
from app.codemap.provider import CodeGraphProvider  # noqa: E402
from app.codemap.registry import ProviderRegistry  # noqa: E402
from app.codemap.service import CodeMapService  # noqa: E402
from app.codemap.skeleton import skeletonize_python  # noqa: E402
from app.core.auth import RateLimiter  # noqa: E402
from app.core.config import ensure_data_dirs  # noqa: E402
from app.core.safe_exec import safe_run  # noqa: E402
from app.core.types import ProbeResult  # noqa: E402
from app.db.base import Base  # noqa: E402


class DemoGraphifyProvider(GraphifyProvider):
    """Subclass ensuring probe returns ProbeResult conforming to ProviderRegistry."""

    def probe(self) -> ProbeResult:
        res = super().probe()
        if isinstance(res, tuple):
            return ProbeResult(name=self.name, ok=res[0], detail=res[1])
        return res
from app.db.models_core import Project  # noqa: E402
from app.db.session import make_engine, make_session_factory  # noqa: E402
from app.memory.context_builder import estimate_tokens  # noqa: E402


def main() -> None:
    """Execute end-to-end code intelligence demonstration."""
    step = "init"
    temp_dir = Path(tempfile.mkdtemp(prefix="gladron_demo_"))
    try:
        # Step 1: Create temp data dir and sample git repo
        step = "create_sample_repo"
        data_root = temp_dir / "data"
        dirs = ensure_data_dirs(data_root)

        repo_dir = temp_dir / "repo"
        repo_dir.mkdir(parents=True, exist_ok=True)

        safe_run(["git", "init"], cwd=repo_dir, timeout_s=10.0)
        safe_run(["git", "config", "user.name", "Demo User"], cwd=repo_dir, timeout_s=5.0)
        safe_run(["git", "config", "user.email", "demo@gladron.local"], cwd=repo_dir, timeout_s=5.0)

        # Write sample code files
        app_dir = repo_dir / "app"
        app_dir.mkdir(parents=True, exist_ok=True)
        src_dir = repo_dir / "src"
        src_dir.mkdir(parents=True, exist_ok=True)

        mod1_code = (
            '"""Module 1: fundamental math utilities."""\n\n'
            "def add_numbers(a: int, b: int) -> int:\n"
            '    """Add two integers together."""\n'
            "    return a + b\n"
        )
        (app_dir / "mod1.py").write_text(mod1_code, encoding="utf-8")

        mod2_code = (
            '"""Module 2: orchestrator service dependent on Module 1."""\n\n'
            "from app.mod1 import add_numbers\n\n"
            "def compute_total(x: int, y: int) -> int:\n"
            '    """Compute total by delegating to Module 1."""\n'
            "    return add_numbers(x, y)\n"
        )
        (app_dir / "mod2.py").write_text(mod2_code, encoding="utf-8")

        mod3_code = (
            '"""Module 3: completely unrelated independent service."""\n\n'
            "def get_system_status() -> str:\n"
            '    """Return health status string."""\n'
            '    return "healthy"\n'
        )
        (app_dir / "mod3.py").write_text(mod3_code, encoding="utf-8")

        ts_code = (
            "export interface SystemConfig {\n"
            "    port: number;\n"
            "    host: string;\n"
            "}\n\n"
            "export function makeConfig(): SystemConfig {\n"
            '    return { port: 8080, host: "localhost" };\n'
            "}\n"
        )
        (src_dir / "types.ts").write_text(ts_code, encoding="utf-8")

        safe_run(["git", "add", "."], cwd=repo_dir, timeout_s=10.0)
        safe_run(["git", "commit", "-m", "initial commit"], cwd=repo_dir, timeout_s=10.0)
        rev_res = safe_run(["git", "rev-parse", "HEAD"], cwd=repo_dir, timeout_s=5.0)
        head_sha = rev_res.stdout.strip()

        file_to_module: Mapping[str, str] = {
            "app/mod1.py": "M1",
            "app/mod2.py": "M2",
            "app/mod3.py": "M3",
            "src/types.ts": "M3",
        }

        # Step 2: Build Trusted Map via ProviderRegistry
        step = "build_trusted_map"
        engine = make_engine(dirs.db_path)
        Base.metadata.create_all(engine)
        session_factory = make_session_factory(engine)
        project_id = "0123456789abcdef0123456789abcdef"

        with session_factory() as session:
            proj = Project(
                id=project_id,
                name="Demo Project",
                target_repo_path=str(repo_dir),
            )
            session.add(proj)
            session.commit()

        builtin_provider = BuiltinAstProvider()
        providers: dict[str, CodeGraphProvider] = {"builtin": builtin_provider}

        sandbox_home = dirs.root / "sandbox"
        sandbox_home.mkdir(parents=True, exist_ok=True)
        try:
            facts = load_facts()
            graphify_cli = shutil.which("graphify")
            cmd_prefix = [graphify_cli] if graphify_cli else [sys.executable, "-m", "graphify"]
            gp = DemoGraphifyProvider(
                command_prefix=cmd_prefix,
                facts=facts,
                sandbox_home=sandbox_home,
            )
            providers["graphify"] = gp
        except Exception as exc:
            # Fallback to builtin provider if graphify CLI is not configured
            _ = exc

        registry = ProviderRegistry(providers, preferred="graphify", fallback="builtin")
        active_provider, degraded = registry.resolve()
        print(f"provider={active_provider.name} degraded={degraded}")

        # Build in Brain-controlled checkout clone, preserving user repo purity
        checkout_dir = temp_dir / "checkout"
        safe_run(["git", "clone", str(repo_dir), str(checkout_dir)], cwd=temp_dir, timeout_s=15.0)

        map_mgr = MapManager(registry=registry, dirs=dirs, session_factory=session_factory)
        map_res = asyncio.run(map_mgr.build_trusted(project_id, checkout_dir, head_sha))
        if not map_res.ok or map_res.out_dir is None:
            raise RuntimeError(f"trusted map build failed: {map_res.message}")
        trusted_dir = map_res.out_dir

        # Step 3: Publish Worker Map & verify git status is empty
        step = "publish_worker_map"
        publish_worker_map(trusted_dir, repo_dir)
        git_stat = safe_run(["git", "status", "--short"], cwd=repo_dir, timeout_s=5.0)
        status_text = git_stat.stdout.strip()
        print(f"git status --short: '{status_text}'")
        if status_text != "":
            raise RuntimeError(f"expected clean git status, got: {status_text}")

        # Step 4: Print skeleton of sample repo with token counts
        step = "skeleton_and_tokens"
        for rel_path in ("app/mod1.py", "app/mod2.py", "app/mod3.py"):
            code_text = (repo_dir / rel_path).read_text(encoding="utf-8")
            skel_text = skeletonize_python(code_text)
            orig_t = estimate_tokens(code_text)
            skel_t = estimate_tokens(skel_text)
            print(f"--- Skeleton for {rel_path} (orig={orig_t} tokens, skel={skel_t} tokens) ---")
            print(skel_text.strip())

        # Step 5: Simulate change in Module 1 and compute blast radius
        step = "blast_radius_regression"
        graph = map_mgr.load_graph(project_id, head_sha)
        if graph is None:
            # Fallback to direct provider load if DB state not queried
            graph = active_provider.load(trusted_dir)

        # Modifying add_numbers in app/mod1.py
        hunk = Hunk(file="app/mod1.py", start=3, end=5)
        radius = compute_blast_radius(
            graph=graph,
            hunks=[hunk],
            deleted_files=[],
            file_to_module=file_to_module,
            current_module_id="M1",
        )
        plan = plan_regression(radius, passed_module_ids=["M1", "M2", "M3"])
        print(f"Blast radius changed symbols: {set(radius.changed_symbols)}")
        print(f"Impacted modules: {sorted(radius.impacted_modules)}")
        print(f"Plan modules to run: {plan.modules_to_run}")

        # Dependents (M2) must be impacted; M3 (unrelated) must NOT be impacted
        if "M2" not in radius.impacted_modules:
            raise RuntimeError("M2 must be in impacted_modules (depends on M1)")
        if "M3" in radius.impacted_modules:
            raise RuntimeError("M3 must NOT be in impacted_modules (unrelated)")
        if "M2" not in plan.modules_to_run:
            raise RuntimeError("M2 must be in plan.modules_to_run")
        if "M3" in plan.modules_to_run:
            raise RuntimeError("M3 must NOT be in plan.modules_to_run")

        # Step 6: Architecture fitness function violation
        step = "architecture_fitness"
        # Layer rule: 'web' layer (mod2) is forbidden to import 'kernel' (mod1)
        rules = ArchitectureRules(
            layers=(
                Layer(
                    name="web",
                    paths=("app/mod2.py",),
                    may_import=frozenset(),
                    forbidden=frozenset({"kernel"}),
                ),
                Layer(
                    name="kernel",
                    paths=("app/mod1.py",),
                    may_import=frozenset(),
                    forbidden=frozenset(),
                ),
                Layer(
                    name="service",
                    paths=("app/mod3.py",),
                    may_import=frozenset(),
                    forbidden=frozenset(),
                ),
            ),
            forbidden_import_patterns=(),
            forbidden_import_allowed_in=(),
            forbid_cycles=True,
            credential_types=frozenset(),
            credential_name_patterns=(),
            sinks=frozenset(),
        )
        sources = {
            "app/mod1.py": mod1_code,
            "app/mod2.py": mod2_code,
            "app/mod3.py": mod3_code,
        }
        findings = run_fitness(graph=graph, sources=sources, rules=rules, changed_files=None)
        print(f"Fitness findings count: {len(findings)}")
        for f in findings:
            print(f"Finding: [{f.rule_id}] {f.message} (file: {f.file})")
        if len(findings) != 1 or findings[0].rule_id != "ARCH_LAYER":
            raise RuntimeError(f"expected 1 ARCH_LAYER finding, got: {findings}")

        # Step 7: Service queries (query, path, explain)
        step = "service_queries"
        limiter = RateLimiter(rate_per_s=50.0, burst=100)
        service = CodeMapService(map_manager=map_mgr, registry=registry, limiter=limiter, max_output_chars=80)

        q_res = service.query(project_id, "how does total calculation work?")
        print(f"Query result: ok={q_res.ok} text='{q_res.text[:40]}...'")

        p_res = service.path(project_id, "app/mod2.py::compute_total", "app/mod1.py::add_numbers")
        print(f"Path result: ok={p_res.ok} text='{p_res.text[:40]}...'")

        e_res = service.explain(project_id, "app/mod1.py::add_numbers")
        print(f"Explain result: ok={e_res.ok} text='{e_res.text[:40]}...'")

        print("DEMO OK")
        sys.exit(0)

    except Exception as exc:
        print(f"DEMO FAILED: {step} ({exc})")
        sys.exit(1)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
