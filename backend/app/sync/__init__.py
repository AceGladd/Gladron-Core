"""Canonical 6-IDE adapter compiler, companion manager, and fleet upgrade engine."""

from __future__ import annotations

from app.sync.companion import CompanionStatus, build_edge_mcp_args, check_companion_status
from app.sync.compiler import ALL_IDES, IdeName, PlanDiffEntry, SyncResult, apply_sync, plan_sync
from app.sync.fleet import FleetManager, FleetProject

__all__ = [
    "ALL_IDES",
    "CompanionStatus",
    "FleetManager",
    "FleetProject",
    "IdeName",
    "PlanDiffEntry",
    "SyncResult",
    "apply_sync",
    "build_edge_mcp_args",
    "check_companion_status",
    "plan_sync",
]
