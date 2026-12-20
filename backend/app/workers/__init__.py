"""Worker base abstractions, CLI catalog, and declarative CLI adapter registry."""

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
from app.workers.process import BoundedTail, ManagedProcess
from app.workers.registry import AdapterRegistry

__all__ = [
    "AdapterRegistry",
    "BoundedTail",
    "CliManifest",
    "DispatchHandle",
    "GenericCliAdapter",
    "ManagedProcess",
    "TaskPackage",
    "WorkerAdapter",
    "WorkerPoll",
    "WorkerState",
    "classify_text",
    "load_manifest",
    "write_task_file",
]
