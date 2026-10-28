"""Generate docs/TECH_REPORT.md from tech-lock.json."""

from __future__ import annotations

import json
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
LOCK_PATH = _ROOT / "tech-lock.json"
REPORT_PATH = _ROOT / "docs" / "TECH_REPORT.md"


def generate_report(lock_path: Path = LOCK_PATH, report_path: Path = REPORT_PATH) -> None:
    """Read tech-lock.json and format tech report markdown document."""
    data = json.loads(lock_path.read_text(encoding="utf-8"))
    generated_at = data.get("generated_at", "UNKNOWN")
    components = data.get("components", [])

    lines: list[str] = [
        "# Technology Stack and Dependency Report",
        "",
        f"Generated at: `{generated_at}`",
        "",
        "## Pinned Stack Overview",
        "",
        "| Component | Kind | Pinned | Latest Stable | Status | License | Released | Why / Rejected Newer |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]

    rejected_sections: list[str] = []
    unknown_components: list[str] = []

    for c in components:
        comp_id = c.get("id", "-")
        kind = c.get("kind", "-")
        pinned = c.get("pinned") or "-"
        latest = c.get("latest_stable") or "-"
        status = c.get("status", "-")
        license_str = c.get("license") or "-"
        rel = c.get("pinned_released_at")
        released_date = rel[:10] if isinstance(rel, str) and len(rel) >= 10 else "-"

        decision = c.get("decision", "")
        rejected_list = c.get("rejected_newer", [])
        if rejected_list:
            why_col = f"{decision} ({len(rejected_list)} newer rejected)"
        else:
            why_col = decision

        lines.append(
            f"| `{comp_id}` | {kind} | `{pinned}` | `{latest}` | `{status}` | {license_str} | {released_date} | {why_col} |"
        )

        if rejected_list:
            rejected_sections.append(f"### `{comp_id}`")
            for r in rejected_list:
                v = r.get("version", "?")
                reason = r.get("reason", "?")
                rejected_sections.append(f"- **`{v}`**: {reason}")
            rejected_sections.append("")

        if status == "UNKNOWN":
            unknown_components.append(f"- **`{comp_id}`**: {decision}")

    lines.append("")
    lines.append("## Rejected newer versions")
    lines.append("")
    if rejected_sections:
        lines.extend(rejected_sections)
    else:
        lines.append("None. All pinned components match latest stable.")
        lines.append("")

    lines.append("## Unknown components")
    lines.append("")
    if unknown_components:
        lines.extend(unknown_components)
    else:
        lines.append("None. All components resolved successfully.")
        lines.append("")

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines), encoding="utf-8")


def main() -> int:
    generate_report()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
