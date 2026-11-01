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
from app.workers.process import BoundedTail, ManagedProcess
from app.workers.registry import AdapterRegistry

__all__ = [
    "AdapterRegistry",
    "AgyFacts",
    "AgyHeadlessAdapter",
    "BoundedTail",
    "DispatchHandle",
    "ManagedProcess",
    "TaskPackage",
    "WorkerAdapter",
    "WorkerPoll",
    "WorkerState",
    "classify_text",
    "load_agy_facts",
    "write_task_file",
]
