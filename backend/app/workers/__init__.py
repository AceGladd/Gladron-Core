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
from app.workers.gui_cdp import (
    CdpAdapter,
    CdpFacts,
    CdpSession,
    PlaywrightCdpSession,
    load_cdp_facts,
)
from app.workers.gui_uia import (
    Clipboard,
    UiaAdapter,
    UiaSafetyGuard,
    WindowInfo,
    WindowProbe,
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
    "CdpAdapter",
    "CdpFacts",
    "CdpSession",
    "CliManifest",
    "Clipboard",
    "DispatchHandle",
    "GenericCliAdapter",
    "ManagedProcess",
    "McpFileAdapter",
    "NudgeChannel",
    "PlaywrightCdpSession",
    "TaskPackage",
    "UiaAdapter",
    "UiaSafetyGuard",
    "WindowInfo",
    "WindowProbe",
    "WorkerAdapter",
    "WorkerPoll",
    "WorkerState",
    "classify_text",
    "load_agy_facts",
    "load_cdp_facts",
    "load_manifest",
    "write_task_file",
]
