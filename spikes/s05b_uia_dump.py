"""Spike s05b: UI Automation control tree dump for Antigravity.

Using uiautomation (read-only):
- Finds top-level windows whose title contains 'Antigravity' (case-insensitive).
- For the first match, dumps a control tree to depth 4 into data.tree as nested dicts:
  {name, control_type, automation_id, class_name, children}
- Constraints: max 400 nodes, names cut to 80 chars, no text values.
- Checks whether an Edit/Document control exists (has_edit_control).
- Never clicks, types, or focuses.
"""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any

import uiautomation as auto

# Ensure workspace root is in sys.path
_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from spikes._common import SpikeResult, utc_iso, write_result


def _dump_node(
    control: Any,
    current_depth: int,
    max_depth: int,
    stats: dict[str, Any],
) -> dict[str, object] | None:
    if stats["count"] >= 400 or current_depth > max_depth:
        return None

    stats["count"] += 1

    ctrl_type = str(getattr(control, "ControlTypeName", "") or "")
    if "edit" in ctrl_type.lower() or "document" in ctrl_type.lower():
        stats["has_edit"] = True

    raw_name = str(getattr(control, "Name", "") or "")
    # Names cut to 80 chars, no text values
    name_cut = raw_name[:80]
    automation_id = str(getattr(control, "AutomationId", "") or "")
    class_name = str(getattr(control, "ClassName", "") or "")

    node: dict[str, object] = {
        "name": name_cut,
        "control_type": ctrl_type,
        "automation_id": automation_id,
        "class_name": class_name,
        "children": [],
    }

    if current_depth < max_depth and stats["count"] < 400:
        children_list: list[dict[str, object]] = []
        try:
            for child in control.GetChildren():
                if stats["count"] >= 400:
                    break
                child_dict = _dump_node(child, current_depth + 1, max_depth, stats)
                if child_dict is not None:
                    children_list.append(child_dict)
        except (OSError, RuntimeError) as exc:
            print(f"Warning: failed reading child control: {exc}", file=sys.stderr)
        node["children"] = children_list

    return node


def main() -> int:
    started_at = utc_iso()
    start_time = time.perf_counter()

    root = auto.GetRootControl()
    matched_window: Any = None
    window_title: str | None = None

    try:
        for child in root.GetChildren():
            title = getattr(child, "Name", "") or ""
            if "antigravity" in str(title).lower():
                matched_window = child
                window_title = str(title)[:80]
                break
    except (OSError, RuntimeError) as exc:
        print(f"Warning: error listing root windows: {exc}", file=sys.stderr)

    evidence: list[str] = []
    notes: list[str] = []
    tree_data: dict[str, object] | None = None
    has_edit_control = False

    if matched_window is not None:
        stats: dict[str, Any] = {"count": 0, "has_edit": False}
        tree_data = _dump_node(matched_window, current_depth=0, max_depth=4, stats=stats)
        has_edit_control = bool(stats["has_edit"])
        status = "PASS"
        evidence.append(f"Found Antigravity window: {window_title}")
        evidence.append(f"Dumped {stats['count']} nodes to depth 4")
        evidence.append(f"has_edit_control: {has_edit_control}")
    else:
        status = "UNVERIFIED"
        notes.append("Antigravity top-level window not found / app not running")

    data: dict[str, object] = {
        "window_found": matched_window is not None,
        "window_title": window_title,
        "has_edit_control": has_edit_control,
        "tree": tree_data,
    }

    result = SpikeResult(
        id="s05b_uia_dump",
        title="Antigravity UI Automation control tree dump",
        status=status,
        evidence=evidence,
        notes=notes,
        data=data,
        started_at=started_at,
        duration_s=round(time.perf_counter() - start_time, 3),
    )

    out_file = write_result(result)
    print(f"s05b_uia_dump: {status} -> {out_file.as_posix()}")

    return 0 if status in {"PASS", "UNVERIFIED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
