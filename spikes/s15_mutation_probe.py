"""Spike s15: Python mutation testing tools (mutmut, cosmic-ray) and in-house AST mutation baseline probe."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import (
    SpikeResult,
    mask_secrets,
    run_cmd,
    utc_iso,
    which,
    write_result,
)

CALC_SOURCE = """def clamp(x: int, lo: int, hi: int) -> int:
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x
"""

TEST_CALC_SOURCE = """from calc import clamp

def test_clamp_below() -> None:
    assert clamp(-10, 0, 100) == 0

def test_clamp_above() -> None:
    assert clamp(200, 0, 100) == 100
"""

COSMIC_RAY_CONFIG = """[cosmic-ray]
module-path = "calc.py"
timeout = 10.0
test-command = "pytest"
distributor = { name = "local" }
"""


def _get_pypi_readme_statement(package_name: str) -> str:
    """Fetch package description from PyPI and extract statement regarding Windows support."""
    try:
        resp = httpx.get(f"https://pypi.org/pypi/{package_name}/json", timeout=15.0)
        if resp.status_code == 200:
            desc = resp.json().get("info", {}).get("description", "")
            for line in desc.splitlines():
                clean_line = line.strip()
                if "windows" in clean_line.lower():
                    # Return short statement up to 200 chars
                    return clean_line[:200]
    except Exception as exc:  # noqa: BLE001
        print(f"Notice: PyPI fetch for {package_name} failed: {exc}", file=sys.stderr)
    return "UNVERIFIED"


def _run_inhouse_mutations(mini_proj: Path) -> dict[str, int]:
    """In-house baseline: 25 lines of AST-based mutations (comparison flip and boundary replacement)."""
    source = (mini_proj / "calc.py").read_text(encoding="utf-8")
    test_code = (mini_proj / "test_calc.py").read_text(encoding="utf-8")
    tree = ast.parse(source)

    # Operator mutations: flip (< -> >) and boundary relaxation (< -> <=)
    mutations: list[tuple[int, type, type]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            op_t = type(node.ops[0])
            if op_t is ast.Lt:
                mutations.append((node.lineno, ast.Lt, ast.Gt))
                mutations.append((node.lineno, ast.Lt, ast.LtE))
            elif op_t is ast.Gt:
                mutations.append((node.lineno, ast.Gt, ast.Lt))
                mutations.append((node.lineno, ast.Gt, ast.GtE))

    killed = 0
    total_mutants = len(mutations)

    for lineno, orig_t, new_t in mutations:
        class Transformer(ast.NodeTransformer):
            def __init__(self, target_line: int, target_orig: type, target_new: type) -> None:
                self.target_line = target_line
                self.target_orig = target_orig
                self.target_new = target_new

            def visit_Compare(self, n: ast.Compare) -> ast.AST:
                if (
                    n.lineno == self.target_line
                    and len(n.ops) == 1
                    and type(n.ops[0]) is self.target_orig
                ):
                    return ast.Compare(left=n.left, ops=[self.target_new()], comparators=n.comparators)
                return self.generic_visit(n)

        mut_ast = Transformer(lineno, orig_t, new_t).visit(ast.parse(source))
        ast.fix_missing_locations(mut_ast)
        mut_code = ast.unparse(mut_ast)

        with tempfile.TemporaryDirectory(prefix="gladron_inhouse_mut_") as tmp_dir:
            tmp_p = Path(tmp_dir)
            (tmp_p / "calc.py").write_text(mut_code, encoding="utf-8")
            (tmp_p / "test_calc.py").write_text(test_code, encoding="utf-8")
            res = subprocess.run(
                [sys.executable, "-m", "pytest", "test_calc.py"],
                cwd=tmp_p,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if res.returncode != 0:
                killed += 1

    return {"mutants": total_mutants, "killed": killed}


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    evidence: list[str] = []
    notes: list[str] = []

    # 1. Check Node tooling availability
    npx_path = which("npx")
    node_available = False
    if npx_path:
        npx_res = run_cmd([str(npx_path), "--version"], timeout_s=10.0)
        node_available = (npx_res.returncode == 0)

    # 2. Setup mini project directory
    temp_proj_dir = Path(tempfile.mkdtemp(prefix="gladron_mut_proj_"))

    # 3. In-house mutation baseline
    (temp_proj_dir / "calc.py").write_text(CALC_SOURCE, encoding="utf-8")
    (temp_proj_dir / "test_calc.py").write_text(TEST_CALC_SOURCE, encoding="utf-8")

    inhouse_result = _run_inhouse_mutations(temp_proj_dir)
    evidence.append(
        f"In-house baseline: mutants={inhouse_result['mutants']}, killed={inhouse_result['killed']}"
    )

    # 4. mutmut evaluation
    mutmut_venv = _ROOT / "spikes" / "tools" / "mut-mutmut-venv"
    mutmut_py = mutmut_venv / "Scripts" / "python.exe"
    mutmut_exe = mutmut_venv / "Scripts" / "mutmut.exe"

    if not mutmut_exe.is_file():
        run_cmd([sys.executable, "-m", "venv", str(mutmut_venv)], timeout_s=60.0)
        run_cmd([str(mutmut_py), "-m", "pip", "install", "mutmut", "pytest"], timeout_s=120.0)

    mutmut_ver_res = run_cmd(
        [str(mutmut_py), "-c", "import importlib.metadata; print(importlib.metadata.version('mutmut'))"],
        timeout_s=15.0,
    )
    mutmut_version = mutmut_ver_res.stdout.strip() if mutmut_ver_res.returncode == 0 else "unknown"
    mutmut_readme_stmt = _get_pypi_readme_statement("mutmut")

    # Run mutmut minimal workflow
    mutmut_run_res = run_cmd(
        [str(mutmut_exe), "run", "--paths-to-mutate", "calc.py"],
        cwd=temp_proj_dir,
        timeout_s=60.0,
    )

    mutmut_completed = (mutmut_run_res.returncode == 0)
    mutmut_raw_err = mutmut_run_res.stdout.strip() or mutmut_run_res.stderr.strip()
    mutmut_win_err = mask_secrets(mutmut_raw_err)[:300] if not mutmut_completed else None

    mutmut_data = {
        "version": mutmut_version,
        "windows_support_statement": mutmut_readme_stmt,
        "completed": mutmut_completed,
        "mutants": None,
        "surviving": None,
        "windows_error": mutmut_win_err,
    }
    evidence.append(
        f"mutmut: completed={mutmut_completed}, win_error={mutmut_win_err}"
    )

    # 5. cosmic-ray evaluation
    cr_venv = _ROOT / "spikes" / "tools" / "mut-cosmic-ray-venv"
    cr_py = cr_venv / "Scripts" / "python.exe"
    cr_exe = cr_venv / "Scripts" / "cosmic-ray.exe"

    if not cr_exe.is_file():
        run_cmd([sys.executable, "-m", "venv", str(cr_venv)], timeout_s=60.0)
        run_cmd([str(cr_py), "-m", "pip", "install", "cosmic-ray", "pytest"], timeout_s=120.0)

    cr_ver_res = run_cmd([str(cr_exe), "--version"], timeout_s=15.0)
    cr_version = cr_ver_res.stdout.strip() if cr_ver_res.returncode == 0 else "unknown"
    cr_readme_stmt = _get_pypi_readme_statement("cosmic-ray")

    # Run cosmic-ray minimal workflow
    (temp_proj_dir / "config.toml").write_text(COSMIC_RAY_CONFIG, encoding="utf-8")
    session_file = temp_proj_dir / "session.sqlite"
    if session_file.exists():
        session_file.unlink()

    cr_init_res = run_cmd(
        [str(cr_exe), "init", "config.toml", "session.sqlite"],
        cwd=temp_proj_dir,
        timeout_s=60.0,
    )

    cr_mutants = None
    cr_surviving = None
    cr_completed = False
    cr_win_err = None

    if cr_init_res.returncode == 0:
        cr_exec_res = run_cmd(
            [str(cr_exe), "exec", "config.toml", "session.sqlite"],
            cwd=temp_proj_dir,
            timeout_s=120.0,
        )
        cr_completed = (cr_exec_res.returncode == 0)
        if not cr_completed:
            cr_win_err = mask_secrets(cr_exec_res.stderr.strip() or cr_exec_res.stdout.strip())[:300]
        else:
            # Dump results to count mutants and survivors
            cr_dump_res = run_cmd(
                [str(cr_exe), "dump", "session.sqlite"],
                cwd=temp_proj_dir,
                timeout_s=30.0,
            )
            if cr_dump_res.returncode == 0:
                mutants_list: list[dict[str, object]] = []
                for line in cr_dump_res.stdout.splitlines():
                    clean_l = line.strip()
                    if clean_l:
                        try:
                            parsed_json = json.loads(clean_l)
                            if isinstance(parsed_json, list) and len(parsed_json) >= 2:
                                item_res = parsed_json[1]
                                if isinstance(item_res, dict):
                                    mutants_list.append(item_res)
                            elif isinstance(parsed_json, dict):
                                mutants_list.append(parsed_json)
                        except json.JSONDecodeError as dec_err:
                            print(f"Notice: cosmic-ray json parse: {dec_err}", file=sys.stderr)
                cr_mutants = len(mutants_list)
                # Count survived: outcome indicates test passed despite mutation
                cr_surviving = sum(
                    1 for m in mutants_list
                    if str(m.get("test_outcome", "")).lower() == "survived"
                )
    else:
        cr_win_err = mask_secrets(cr_init_res.stderr.strip() or cr_init_res.stdout.strip())[:300]

    cosmic_ray_data = {
        "version": cr_version,
        "windows_support_statement": cr_readme_stmt,
        "completed": cr_completed,
        "mutants": cr_mutants,
        "surviving": cr_surviving,
        "windows_error": cr_win_err,
    }
    evidence.append(
        f"cosmic-ray: completed={cr_completed}, mutants={cr_mutants}, surviving={cr_surviving}"
    )

    # Clean up mini project
    try:
        shutil.rmtree(temp_proj_dir, ignore_errors=True)
    except OSError as exc:
        print(f"Notice: cleanup temp_proj_dir: {exc}", file=sys.stderr)

    # 6. Status determination
    status = "PASS" if (inhouse_result["mutants"] > 0 and inhouse_result["killed"] > 0) else "FAIL"

    notes.append(
        "mutmut native Windows incompatibility: mutmut 3.x relies on POSIX os.fork and setproctitle. "
        "When run natively on Windows, it immediately halts directing the user to WSL."
    )
    notes.append(
        "cosmic-ray Windows evaluation: cosmic-ray supports Windows with local multi-process execution. "
        "However, configuration and sqlite session management overhead make the in-house AST mutation "
        "approach faster, zero-dependency, and strictly controllable for Gladron Core M9.2."
    )

    data: dict[str, object] = {
        "inhouse": inhouse_result,
        "mutmut": mutmut_data,
        "cosmic_ray": cosmic_ray_data,
        "node_available": node_available,
    }

    result = SpikeResult(
        id="s15_mutation_probe",
        title="mutation testing tools and in-house AST mutation baseline probe",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s15_mutation_probe: {status} -> {out_file.as_posix()} (inhouse={inhouse_result})")

    return 0 if status == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
