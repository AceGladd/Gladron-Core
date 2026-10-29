"""Standard context section providers for Gladron prompt construction."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.enums import AdrStatus
from app.core.errors import NotFoundError
from app.core.redactor import get_redactor
from app.core.types import Section
from app.db import models_core, models_ext
from app.db.session import session_scope
from app.memory.adr import AdrService
from app.memory.brain_store import BrainStore
from app.memory.context_builder import (
    PRIORITY,
    ContextRequest,
    ContextSectionProvider,
    fence_untrusted,
)
from app.memory.rules import RulesStore, render_for_prompt

__all__ = [
    "ActiveRulesProvider",
    "AdrConstraintsProvider",
    "FailureContextProvider",
    "InvariantsProvider",
    "ModuleSpecProvider",
    "ThreadSummaryProvider",
    "default_providers",
]


class InvariantsProvider:
    """Provides non-truncatable project invariants from Core.md."""

    def __init__(self, brain_for: Callable[[str], BrainStore]) -> None:
        self.name = "INVARIANTS"
        self.priority = PRIORITY["INVARIANTS"]
        self._brain_for = brain_for

    def render(self, request: ContextRequest) -> Section | None:
        """Render Core.md invariants or return None if missing or empty."""
        brain = self._brain_for(request.project_id)
        if not brain.exists("Core.md"):
            return None
        text = brain.read_text("Core.md").strip()
        if not text:
            return None
        return Section(name=self.name, priority=self.priority, text=text, truncatable=False)


class ActiveRulesProvider:
    """Provides active rules matching requested scopes."""

    def __init__(self, brain_for: Callable[[str], BrainStore]) -> None:
        self.name = "ACTIVE_RULES"
        self.priority = PRIORITY["ACTIVE_RULES"]
        self._brain_for = brain_for

    def render(self, request: ContextRequest) -> Section | None:
        """Render active rules or return None if empty."""
        brain = self._brain_for(request.project_id)
        raw_scopes = request.extras.get("scopes", ("all",))
        if isinstance(raw_scopes, (tuple, list)) and all(isinstance(x, str) for x in raw_scopes):
            scopes: Sequence[str] = tuple(raw_scopes)
        else:
            scopes = ("all",)

        store = RulesStore(brain)
        rules = store.list_active(scopes)
        text = render_for_prompt(rules).strip()
        if not text:
            return None
        return Section(name=self.name, priority=self.priority, text=text, truncatable=True)


class AdrConstraintsProvider:
    """Provides architectural constraints from accepted ADRs."""

    def __init__(self, adrs: AdrService) -> None:
        self.name = "ADR_CONSTRAINTS"
        self.priority = PRIORITY["ADR_CONSTRAINTS"]
        self._adrs = adrs

    def render(self, request: ContextRequest) -> Section | None:
        """Render at most 12 accepted ADRs with canonical enforce JSON and body preview."""
        accepted = self._adrs.list(request.project_id, status=AdrStatus.ACCEPTED)
        if not accepted:
            return None

        adrs_subset = accepted[:12]
        blocks: list[str] = []
        for doc in adrs_subset:
            enf_json = json.dumps(doc.enforce.model_dump(mode="json"), sort_keys=True, indent=2)
            body_snippet = doc.body_markdown[:600].strip()
            blocks.append(f"### {doc.key} — {doc.title}\n{enf_json}\n\n{body_snippet}")

        text = "\n\n".join(blocks).strip()
        return Section(name=self.name, priority=self.priority, text=text, truncatable=True)


class ModuleSpecProvider:
    """Provides authoritative task specifications, constraints, and contracts for active module."""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        protected_paths: Callable[[str], Sequence[str]],
    ) -> None:
        self.name = "MODULE_SPEC"
        self.priority = PRIORITY["MODULE_SPEC"]
        self._session_factory = session_factory
        self._protected_paths = protected_paths

    def render(self, request: ContextRequest) -> Section | None:
        """Render module specification and freeze metadata; raises NotFoundError if unknown."""
        if request.module_id is None:
            return None

        with session_scope(self._session_factory) as s:
            p = s.get(models_core.Project, request.project_id)
            if p is None:
                raise NotFoundError(f"project '{request.project_id}' not found")
            mod = s.scalar(
                select(models_core.Module).where(
                    models_core.Module.project_id == request.project_id,
                    models_core.Module.id == request.module_id,
                )
            )
            if mod is None:
                raise NotFoundError(
                    f"module '{request.module_id}' not found for project '{request.project_id}'"
                )
            order_index = mod.order_index
            title = mod.title
            description = mod.description
            acceptance_criteria = list(mod.acceptance_criteria)
            allowed_paths = list(mod.allowed_paths)
            allowed_dependencies = list(mod.allowed_dependencies)

            latest_freeze = s.scalar(
                select(models_ext.ContractFreeze)
                .where(models_ext.ContractFreeze.project_id == request.project_id)
                .order_by(models_ext.ContractFreeze.contract_version.desc())
                .limit(1)
            )
            freeze_files: dict[str, Any] = dict(latest_freeze.files_json) if latest_freeze else {}

        prot_paths = self._protected_paths(request.project_id)

        lines: list[str] = [
            f"Module {order_index}: {title}",
            description.strip(),
            "",
            "Acceptance criteria:",
        ]
        if acceptance_criteria:
            for idx, crit in enumerate(acceptance_criteria, 1):
                lines.append(f"{idx}. {crit}")
        else:
            lines.append("None recorded.")
        lines.append("")

        lines.append("Allowed paths:")
        if allowed_paths:
            lines.extend(f"- {p_path}" for p_path in allowed_paths)
        else:
            lines.append("None recorded.")
        lines.append("")

        lines.append("Allowed dependencies (anything else requires gladron_propose_dependency):")
        if allowed_dependencies:
            lines.extend(f"- {dep}" for dep in allowed_dependencies)
        else:
            lines.append("None recorded.")
        lines.append("")

        lines.append("Protected paths (never edit):")
        if prot_paths:
            lines.extend(f"- {pp}" for pp in prot_paths)
        else:
            lines.append("None recorded.")
        lines.append("")

        lines.append("Frozen contract files:")
        valid_freeze = {k: v for k, v in freeze_files.items() if not k.startswith("__")}
        if valid_freeze:
            for fpath in sorted(valid_freeze):
                fsha = str(valid_freeze[fpath])
                lines.append(f"- {fpath} sha256:{fsha[:12]}")
        else:
            lines.append("none")
        lines.append("")

        if request.purpose == "fix":
            commit_msg = f"[GLADRON-MOD-{order_index}] {title}. fix attempt {request.attempt}"
        else:
            commit_msg = f"[GLADRON-MOD-{order_index}] {title}"
        lines.append(f"Required commit message: {commit_msg}")

        handoff_inst = (
            f"Write .gladron/handoff/mod-{order_index}.json with keys module, attempt, status, summary, "
            "files_changed, commands_run, open_questions, dependencies_added"
        )
        lines.append(handoff_inst)
        lines.append("Never run git push.")

        full_text = "\n".join(lines).strip()
        redacted_text = get_redactor().redact(full_text)
        return Section(name=self.name, priority=self.priority, text=redacted_text, truncatable=True)


class ThreadSummaryProvider:
    """Provides historical thread summaries from Threads.md."""

    def __init__(self, brain_for: Callable[[str], BrainStore]) -> None:
        self.name = "THREAD_SUMMARY"
        self.priority = PRIORITY["THREAD_SUMMARY"]
        self._brain_for = brain_for

    def render(self, request: ContextRequest) -> Section | None:
        """Render Threads.md content or None if empty or in initial state."""
        brain = self._brain_for(request.project_id)
        if not brain.exists("Threads.md"):
            return None
        raw = brain.read_text("Threads.md").strip()
        if not raw or "_No completed modules yet._" in raw:
            return None
        return Section(name=self.name, priority=self.priority, text=raw, truncatable=True)


class FailureContextProvider:
    """Provides fenced failure diagnostics, findings, and human whisper for fix attempts."""

    def __init__(self) -> None:
        self.name = "FAILURE_CONTEXT"
        self.priority = PRIORITY["FAILURE_CONTEXT"]

    def render(self, request: ContextRequest) -> Section | None:
        """Render structured failure report when purpose is fix and failure mapping is supplied."""
        if request.purpose != "fix":
            return None
        failure = request.extras.get("failure")
        if not isinstance(failure, Mapping):
            return None

        attempt = failure.get("attempt", request.attempt)
        findings_md = str(failure.get("findings_markdown") or "")
        test_output_tail = str(failure.get("test_output_tail") or "")
        forensic = failure.get("forensic")
        raw_do_not = failure.get("do_not")
        whisper = failure.get("human_whisper")

        lines: list[str] = [f"Attempt {attempt} failed.", ""]

        lines.append("Normalized findings:")
        lines.append(fence_untrusted("findings", findings_md, max_chars=12000))
        lines.append("")

        if forensic and isinstance(forensic, str) and forensic.strip():
            lines.append("Brain analysis:")
            lines.append(fence_untrusted("forensic", forensic, max_chars=20000))
            lines.append("")

        lines.append("Do NOT repeat these approaches:")
        do_not_items: list[str] = []
        if isinstance(raw_do_not, Sequence) and not isinstance(raw_do_not, (str, bytes)):
            for item in raw_do_not[:10]:
                clean_item = " ".join(str(item).split())[:300].strip()
                if clean_item:
                    do_not_items.append(f"- {clean_item}")
        if do_not_items:
            lines.extend(do_not_items)
        else:
            lines.append("None recorded.")
        lines.append("")

        if whisper and isinstance(whisper, str) and whisper.strip():
            clean_whisper = " ".join(whisper.split())[:1000].strip()
            if clean_whisper:
                lines.append("Human note (from the project owner):")
                lines.append(clean_whisper)
                lines.append("")

        lines.append("Test output tail:")
        tail_cut = test_output_tail[-6000:] if len(test_output_tail) > 6000 else test_output_tail
        lines.append(fence_untrusted("test-output", tail_cut, max_chars=6000))

        text = "\n".join(lines).strip()
        return Section(name=self.name, priority=self.priority, text=text, truncatable=True)


def default_providers(
    *,
    brain_for: Callable[[str], BrainStore],
    adrs: AdrService,
    session_factory: sessionmaker[Session],
    protected_paths: Callable[[str], Sequence[str]],
) -> list[ContextSectionProvider]:
    """Return default sequence of section providers."""
    return [
        InvariantsProvider(brain_for),
        ActiveRulesProvider(brain_for),
        AdrConstraintsProvider(adrs),
        ModuleSpecProvider(session_factory, protected_paths=protected_paths),
        ThreadSummaryProvider(brain_for),
        FailureContextProvider(),
    ]
