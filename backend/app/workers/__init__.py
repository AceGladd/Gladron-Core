"""Worker base abstractions, protocols, registry, and dispatch coordination."""

from app.workers.agy_headless import (
    AgyFacts,
    AgyHeadlessAdapter,
    load_agy_facts,
)
from app.workers.base import (
    DispatchHandle,
    TaskPackage,
    WorkerAdapter,
    WorkerPoll,
    WorkerState,
    classify_text,
    write_task_file,
)
from app.workers.generic_cli import (
    CliManifest,
    GenericCliAdapter,
    load_manifest,
)
from app.workers.mcp_file import (
    McpFileAdapter,
    NudgeChannel,
)
from app.workers.process import BoundedTail, ManagedProcess
from app.workers.registry import AdapterRegistry

__all__ = [
    "AdapterRegistry",
    "AgyFacts",
    "AgyHeadlessAdapter",
    "BoundedTail",
    "CliManifest",
    "DispatchHandle",
    "GenericCliAdapter",
    "ManagedProcess",
    "McpFileAdapter",
    "NudgeChannel",
    "TaskPackage",
    "WorkerAdapter",
    "WorkerPoll",
    "WorkerState",
    "classify_text",
    "load_agy_facts",
    "load_manifest",
    "write_task_file",
]
