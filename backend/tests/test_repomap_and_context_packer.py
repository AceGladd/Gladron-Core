"""Deterministic offline tests for PageRank RepoMap and Anti-Over-Pruning Context Packer."""

from __future__ import annotations

from pathlib import Path

from app.codemap.context_packer import pack_task_context
from app.codemap.provider import CodeGraph, Confidence, Edge, EdgeKind, Symbol, SymbolKind
from app.codemap.repomap import build_focus_repo_map, build_repo_map


def _build_sample_polyglot_repo(repo: Path) -> None:
    """Create a multi-file Python + TypeScript repo where core.py is imported by 5 modules."""
    (repo / "pkg").mkdir(parents=True)
    (repo / "web").mkdir(parents=True)

    (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    (repo / "pkg" / "core.py").write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "",
                "class CoreEngine:",
                '    """Central hub engine imported across modules."""',
                "",
                "    def compute_score(self, value: int) -> int:",
                "        return value * 2",
                "",
                "def normalize_key(raw: str) -> str:",
                "    return raw.strip().lower()",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    for idx in range(1, 6):
        (repo / "pkg" / f"consumer_{idx}.py").write_text(
            "\n".join(
                [
                    "from __future__ import annotations",
                    "from pkg.core import CoreEngine, normalize_key",
                    "",
                    f"def run_consumer_{idx}(engine: CoreEngine, key: str) -> int:",
                    "    clean = normalize_key(key)",
                    "    return engine.compute_score(len(clean))",
                    "",
                ]
            ),
            encoding="utf-8",
            newline="\n",
        )

    (repo / "pkg" / "leaf_util.py").write_text(
        "def unused_helper(x: int) -> int:\n    return x + 1\n",
        encoding="utf-8",
        newline="\n",
    )

    (repo / "web" / "types.ts").write_text(
        "export interface MetricsPayload {\n  score: number;\n  label: string;\n}\n",
        encoding="utf-8",
        newline="\n",
    )
    (repo / "web" / "panel.ts").write_text(
        "\n".join(
            [
                "import { MetricsPayload } from './types';",
                "",
                "export function renderMetrics(payload: MetricsPayload): string {",
                "  return `${payload.label}: ${payload.score}`;",
                "}",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )


def test_repomap_pagerank_ranks_core_hub_file_highest_and_is_byte_deterministic(tmp_path: Path) -> None:
    """Hub file pkg/core.py imported by 5 modules ranks #1 and yields identical map_sha256 across runs."""
    repo = tmp_path / "repo"
    _build_sample_polyglot_repo(repo)

    res1 = build_repo_map(repo, commit_sha="abc1234", token_budget=2_000)
    res2 = build_repo_map(repo, commit_sha="abc1234", token_budget=2_000)

    assert res1.map_sha256 == res2.map_sha256
    assert res1.text == res2.text
    assert res1.commit_sha == "abc1234"
    assert res1.files_included[0] == "pkg/core.py"
    assert res1.ranked_scores[0][0] == "pkg/core.py"
    assert "CoreEngine" in res1.text
    assert "renderMetrics" in res1.text or "MetricsPayload" in res1.text

    # Task-focused mode shifts focus to web/panel.ts without mutating global map
    focused = build_focus_repo_map(
        repo,
        focus_files=["web/panel.ts"],
        focus_symbols=["MetricsPayload"],
        token_budget=1_200,
    )
    assert focused.ranked_scores[0][0] in ("web/panel.ts", "web/types.ts")
    assert focused.tokens <= 1_200


def test_repomap_respects_token_budget_without_cutting_signatures(tmp_path: Path) -> None:
    """Tight token budget never exceeds limit and never truncates mid-signature."""
    repo = tmp_path / "big_repo"
    (repo / "mod").mkdir(parents=True)
    for idx in range(12):
        funcs = "\n\n".join(
            f"def handler_{idx}_{j}(alpha: int, beta: str) -> tuple[int, str]:\n"
            f'    """Handle step {j} for module {idx}."""\n'
            f"    return (alpha + {j}, beta)\n"
            for j in range(6)
        )
        (repo / "mod" / f"service_{idx:02d}.py").write_text(funcs, encoding="utf-8", newline="\n")

    budget = 160
    res = build_repo_map(repo, token_budget=budget)
    assert res.tokens <= budget
    assert len(res.files_included) >= 1
    assert len(res.files_included) < res.total_repo_files
    # Every included def line must end cleanly with ':' (no mid-signature truncation)
    for line in res.text.splitlines():
        if line.lstrip().startswith("def "):
            assert line.rstrip().endswith(":"), f"Truncated signature line: {line!r}"


def test_context_packer_auto_expands_local_helper_and_imported_type(tmp_path: Path) -> None:
    """Anti-over-pruning pulls referenced local helper, imported dataclass/model, and 1-hop caller."""
    repo = tmp_path / "ctx_repo"
    (repo / "billing").mkdir(parents=True)
    (repo / "billing" / "__init__.py").write_text("", encoding="utf-8", newline="\n")

    (repo / "billing" / "models.py").write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "from dataclasses import dataclass",
                "",
                "@dataclass(frozen=True)",
                "class InvoiceLine:",
                "    sku: str",
                "    unit_cents: int",
                "    quantity: int",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    (repo / "billing" / "calc.py").write_text(
        "\n".join(
            [
                "from __future__ import annotations",
                "from billing.models import InvoiceLine",
                "",
                "def _apply_tax(subtotal_cents: int, rate_bps: int) -> int:",
                "    return subtotal_cents + (subtotal_cents * rate_bps) // 10_000",
                "",
                "def price_invoice(lines: list[InvoiceLine], rate_bps: int) -> int:",
                "    subtotal = sum(line.unit_cents * line.quantity for line in lines)",
                "    return _apply_tax(subtotal, rate_bps)",
                "",
                "def unrelated_report() -> str:",
                "    return 'ignored'",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    (repo / "billing" / "api.py").write_text(
        "\n".join(
            [
                "from billing.calc import price_invoice",
                "from billing.models import InvoiceLine",
                "",
                "def checkout_total(items: list[InvoiceLine]) -> int:",
                "    return price_invoice(items, 825)",
                "",
            ]
        ),
        encoding="utf-8",
        newline="\n",
    )

    # Build a minimal CodeGraph capturing caller relationship api.checkout_total -> calc.price_invoice
    sym_target = Symbol(
        id="s_price",
        name="price_invoice",
        kind=SymbolKind.FUNCTION,
        file="billing/calc.py",
        line_start=7,
        line_end=9,
    )
    sym_caller = Symbol(
        id="s_checkout",
        name="checkout_total",
        kind=SymbolKind.FUNCTION,
        file="billing/api.py",
        line_start=4,
        line_end=5,
    )
    graph = CodeGraph(
        symbols=[sym_target, sym_caller],
        edges=[
            Edge(
                source="s_checkout",
                target="s_price",
                kind=EdgeKind.CALLS,
                confidence=Confidence.EXTRACTED,
                provenance="test",
            )
        ],
    )

    report = pack_task_context(
        repo,
        targets=[("billing/calc.py", "price_invoice")],
        graph=graph,
        token_budget=4_000,
    )

    assert report.tokens_used <= 4_000
    assert report.truncated_count == 0
    assert "billing/calc.py::_apply_tax" in report.auto_expanded_deps
    assert "billing/models.py::InvoiceLine" in report.auto_expanded_deps
    assert "billing/api.py::checkout_total" in report.auto_expanded_deps
    # Full local helper, imported dataclass fields, target imports, and reverse caller signature present
    assert "def _apply_tax(" in report.rendered
    assert "unit_cents: int" in report.rendered
    assert "from billing.models import InvoiceLine" in report.rendered
    assert "checkout_total" in report.rendered
    # Unrelated sibling function was NOT pulled in
    assert "unrelated_report" not in report.rendered
