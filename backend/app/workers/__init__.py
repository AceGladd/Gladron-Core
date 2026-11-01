"""Worker base abstractions, protocols, registry, and dispatch coordination."""

from app.workers.base import (
    DispatchHandle,
    TaskPackage,
    WorkerAdapter,
    WorkerPoll,
    WorkerState,
    classify_text,
    write_task_file,
)
from app.workers.process import BoundedTail, ManagedProcess
from app.workers.registry import AdapterRegistry

__all__ = [
    "AdapterRegistry",
    "BoundedTail",
    "DispatchHandle",
    "ManagedProcess",
    "TaskPackage",
    "WorkerAdapter",
    "WorkerPoll",
    "WorkerState",
    "classify_text",
    "write_task_file",
]
