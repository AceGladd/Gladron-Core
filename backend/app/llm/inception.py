"""Inception orchestration pipeline, footprint report, lock generation, and ADR creation."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final, Literal

from sqlalchemy.orm import Session

from app.core.enums import AdrStatus, AutonomyMode, Severity
from app.core.errors import NotFoundError, ValidationFailure
from app.db.models_core import Project
from app.llm.inception_interview import (
    Answer,
    DecisionStore,
    Fork,
    Option,
    derive_forks,
    mandatory_forks,
    resolve_forks,
    spec_facts_from,
)
from app.llm.inception_stack import (
    StackAssessment,
    StackChallenger,
    StackChallengeReport,
    TechMention,
)
from app.llm.router import LLMRouter
from app.memory.actor import UserActor, require_user
from app.memory.adr import AdrDoc, AdrService, EnforceRules
from app.techintel.flow import MetadataSource
from app.techintel.resolver import (
    ResolveContext,
    Selection,
    candidates_from_npm,
    candidates_from_pypi,
    select_version,
)
from app.techintel.tech_lock import (
    Component,
    Rejected,
    Source,
    TechLock,
    Vuln,
    WindowsInfo,
    write_lock,
)

DEFAULT_PACKAGING_SIZE_NOTE: Final[str] = "not measured; build a trial package to know"


def utcnow() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(UTC)


def to_iso_z(dt: datetime | None) -> str:
    """Format datetime as UTC ISO-8601 string with Z suffix."""
    if dt is None:
        return ""
    dt_utc = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return dt_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True, slots=True)
class FootprintRow:
    """Installed size and classification for a single project component."""

    component: str
    size_bytes: int | None
    label: Literal["MEASURED", "ESTIMATE", "UNKNOWN"]
    source: str


@dataclass(frozen=True, slots=True)
class PackagingOption:
    """Target desktop application packaging strategy and qualitative tradeoffs."""

    name: str
    pros: tuple[str, ...]
    cons: tuple[str, ...]
    size_note: str
    label: Literal["ESTIMATE"] = "ESTIMATE"


@dataclass(frozen=True, slots=True)
class FootprintReport:
    """Aggregated footprint metrics and desktop packaging evaluations."""

    rows: tuple[FootprintRow, ...]
    total_measured_bytes: int
    packaging: tuple[PackagingOption, ...]
    notes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class InceptionResult:
    """Outcome of an inception phase execution run."""

    status: Literal["needs_decision", "awaiting_plan_approval"]
    report: StackChallengeReport | None
    pending_forks: tuple[Fork, ...]
    footprint: FootprintReport | None
    adr_keys: tuple[str, ...]
    lock_path: Path | None
    notes: tuple[str, ...]


def build_footprint(
    assessments: Sequence[StackAssessment],
    quarantine_sizes: Mapping[str, int | None],
) -> FootprintReport:
    """Construct deterministic footprint report from quarantine measurements and packaging models."""
    rows: list[FootprintRow] = []
    total_measured = 0
    notes: list[str] = []

    seen_names: set[str] = set()
    for name, size_val in quarantine_sizes.items():
        seen_names.add(name.lower())
        if isinstance(size_val, int):
            label: Literal["MEASURED", "ESTIMATE", "UNKNOWN"] = "MEASURED"
            total_measured += size_val
            src = "quarantine"
        else:
            label = "UNKNOWN"
            src = "unmeasured"
        rows.append(FootprintRow(component=name, size_bytes=size_val, label=label, source=src))

    rows.extend(
        FootprintRow(
            component=a.name,
            size_bytes=None,
            label="UNKNOWN",
            source="unmeasured",
        )
        for a in assessments
        if a.name.lower() not in seen_names
    )

    packaging_options = (
        PackagingOption(
            name="system webview shell",
            pros=("Small distribution size", "Decoupled engine updates"),
            cons=("Requires OS webview availability", "Platform-specific rendering differences"),
            size_note=DEFAULT_PACKAGING_SIZE_NOTE,
            label="ESTIMATE",
        ),
        PackagingOption(
            name="bundled Chromium",
            pros=("Uniform cross-platform browser engine", "Predictable CSS layout"),
            cons=("Large installer footprint", "Requires bundled engine updates"),
            size_note=DEFAULT_PACKAGING_SIZE_NOTE,
            label="ESTIMATE",
        ),
        PackagingOption(
            name="PyInstaller one-folder",
            pros=("Self-contained Python runtime folder", "Simple directory distribution"),
            cons=("File extraction and directory size overhead", "Slower cold start"),
            size_note=DEFAULT_PACKAGING_SIZE_NOTE,
            label="ESTIMATE",
        ),
        PackagingOption(
            name="Nuitka",
            pros=("Compiled C binary", "Source code obfuscation and native execution"),
            cons=("Extended compilation build duration", "Complex C compiler setup"),
            size_note=DEFAULT_PACKAGING_SIZE_NOTE,
            label="ESTIMATE",
        ),
    )

    if not quarantine_sizes:
        notes.append("No quarantine size measurements available; all footprint entries unmeasured.")

    return FootprintReport(
        rows=tuple(rows),
        total_measured_bytes=total_measured,
        packaging=packaging_options,
        notes=tuple(notes),
    )


def adr_from_decision(
    *,
    key: str,
    fork: Fork,
    answer: Answer,
    chosen: Option,
    alternatives_rejected: Sequence[Option],
    evidence_summary: Sequence[str],
    mentioned: Collection[str] = (),
    on: date | None = None,
) -> AdrDoc:
    """Create a proposed Architecture Decision Record from an interview fork decision."""
    forbidden_deps: list[str] = []
    runtime_constraints: dict[str, str] = {}

    # Rule 1: for replace-<slug> forks where chosen option is not 'keep as specified'
    if fork.id.startswith("replace-"):
        slug = fork.id[len("replace-") :]
        chosen_label_lower = chosen.label.strip().lower()
        if chosen.id != "keep" and "keep" not in chosen_label_lower:
            forbidden_deps.append(slug)

    # Rule 2: for persistence choosing SQLite -> forbidden_dependencies += mentioned DB services
    if fork.id == "persistence" and "sqlite" in chosen.id.lower():
        mentioned_lower = {m.lower() for m in mentioned}
        forbidden_deps.extend(d for d in ("psycopg2", "pymongo", "redis") if d in mentioned_lower)

    # Rule 3: for packaging store runtime_constraints["packaging"] = option_id
    if fork.id == "packaging":
        runtime_constraints["packaging"] = chosen.id

    evidence_lines = (
        "\n".join(f"- {e}" for e in evidence_summary)
        if evidence_summary
        else "No external evidence cited."
    )
    rejected_lines = (
        "\n".join(f"- {alt.label}: {alt.tradeoffs}" for alt in alternatives_rejected)
        if alternatives_rejected
        else "None recorded."
    )

    sections = [
        "## Context",
        fork.question,
        "",
        evidence_lines,
        "",
        "## Decision",
        f"Selected: {chosen.label}",
        "",
        chosen.tradeoffs,
    ]
    if answer.note:
        sections.extend(["", f"Decision note: {answer.note}"])

    sections.extend([
        "",
        "## Alternatives rejected",
        rejected_lines,
        "",
        "## Consequences",
        f"Project architecture adheres to selected option {chosen.id!r}.",
        "",
        "## Security implications",
        "Enforceable architectural constraints populated in ADR front matter.",
    ])

    enforce = EnforceRules(
        forbidden_dependencies=tuple(sorted(set(forbidden_deps))),
        runtime_constraints=runtime_constraints,
    )

    return AdrDoc(
        key=key,
        title=f"{fork.id}: {chosen.label}",
        status=AdrStatus.PROPOSED,
        date=on if on is not None else utcnow().date(),
        enforce=enforce,
        body_markdown="\n".join(sections),
    )


def build_project_lock(
    *,
    mentions: Sequence[TechMention],
    selections: Mapping[str, Selection],
    now: datetime,
    policy_sha256: str,
    sources_by_name: Mapping[str, Sequence[Source]] | None = None,
) -> tuple[TechLock, list[str]]:
    """Build canonical tech-lock document for resolved project mentions with provenance sources."""
    components: list[Component] = []
    notes: list[str] = []
    seen_ids: set[str] = set()

    for m in mentions:
        cid = m.name.strip().lower().replace("_", "-")
        if cid in seen_ids:
            continue

        sel = selections.get(m.name) or selections.get(cid)
        if sel is None or sel.pinned is None:
            notes.append(f"Mention {m.name!r} omitted from lock: no pinnable version found.")
            continue

        seen_ids.add(cid)
        pinned = sel.pinned
        latest = sel.latest_stable or pinned

        if m.ecosystem == "npm":
            kind = "npm-package"
            default_url = f"https://registry.npmjs.org/{cid}"
        else:
            kind = "python-package"
            default_url = f"https://pypi.org/pypi/{cid}/json"

        if sources_by_name and (cid in sources_by_name or m.name in sources_by_name):
            sources_seq = sources_by_name.get(cid) or sources_by_name.get(m.name)
            sources = list(sources_seq) if sources_seq else []
        else:
            sources = []

        if not sources:
            sources = [Source(url=default_url, retrieved_at=to_iso_z(now), sha256="0" * 64)]

        windows_info = WindowsInfo(
            binary_artifact=pinned.has_windows_artifact,
            native_build_required=pinned.native_build_required,
        )

        rejected = [Rejected(version=ver, reason=r) for ver, r in sel.rejected_newer]

        vulns = [
            Vuln(
                id=f"VULN-{cid}-{pinned.version}",
                severity=sev if isinstance(sev, Severity) else Severity(str(sev).upper()),
                fixed_in=None,
            )
            for sev in pinned.vuln_severities
        ]

        comp = Component(
            id=cid,
            kind=kind,
            pinned=pinned.version,
            pinned_released_at=to_iso_z(pinned.released_at) if pinned.released_at else None,
            latest_stable=latest.version,
            latest_released_at=to_iso_z(latest.released_at) if latest.released_at else None,
            status=sel.status,
            eol_date=None,
            vulns=vulns,
            license=pinned.license,
            windows=windows_info,
            rejected_newer=rejected,
            sources=sources,
            decision="selected during inception",
            adr=None,
        )
        components.append(comp)

    lock = TechLock(
        schema_=1,
        generated_at=to_iso_z(now),
        policy_sha256=policy_sha256,
        components=components,
    )
    return lock, notes


def _detect_mandatory_reasons(
    assessments: Sequence[StackAssessment],
    notes: Sequence[str],
) -> list[str]:
    """Identify policy conditions requiring mandatory user decisions."""
    mand_reasons: list[str] = []

    for a in assessments:
        evidence_text = (
            a.name
            + " "
            + a.ops_overhead.rationale
            + " "
            + " ".join(e.detail for e in a.ops_overhead.evidence)
            + " "
            + a.windows_compat.rationale
            + " "
            + " ".join(e.detail for e in a.windows_compat.evidence)
            + " "
            + a.attack_surface.rationale
            + " "
            + " ".join(e.detail for e in a.attack_surface.evidence)
        ).lower()

        if any(k in evidence_text for k in ("copyleft", "license_conflict", "gpl", "agpl")):
            mand_reasons.append("license_conflict")

        has_high_crit = a.attack_surface.rating == "HIGH" and any(
            k in e.detail.lower() for e in a.attack_surface.evidence for k in ("vuln", "cve", "critical")
        )
        if has_high_crit and not a.alternatives:
            mand_reasons.append("unsafe_vulnerability_dead_end")

    mand_reasons.extend("license_conflict" for note in notes if "copyleft" in note.lower())

    return list(dict.fromkeys(mand_reasons))


class InceptionPipeline:
    """Coordinates technology stack challenge, interview decision tree, ADRs, and lock generation."""

    def __init__(
        self,
        *,
        challenger: StackChallenger,
        decisions: DecisionStore,
        adrs: AdrService,
        metadata: MetadataSource,
        lock_path_for: Callable[[str], Path],
        context_for: Callable[[str | None], ResolveContext],
        policy_sha256: str,
        session_factory: Callable[[], Session],
        router: LLMRouter | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.challenger = challenger
        self.decisions = decisions
        self.adrs = adrs
        self.metadata = metadata
        self.lock_path_for = lock_path_for
        self.context_for = context_for
        self.policy_sha256 = policy_sha256
        self.session_factory = session_factory
        self.router = router
        self.clock = clock

    async def run(
        self,
        project_id: str,
        spec: str,
        *,
        mode: AutonomyMode,
        deep: bool = False,
    ) -> InceptionResult:
        """Execute the inception pipeline, returning needs_decision or awaiting_plan_approval."""
        now = self.clock()
        spec_sha256 = hashlib.sha256(spec.encode("utf-8")).hexdigest()

        # Step 1: load progress from Project.settings_json["inception"]
        with self.session_factory() as session:
            proj = session.get(Project, project_id)
            if proj is None:
                raise NotFoundError(f"Project {project_id!r} not found", details={"project_id": project_id})
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            inception_dict: dict[str, Any] = (
                dict(s_json.get("inception", {})) if isinstance(s_json.get("inception"), dict) else {}
            )

        saved_report_raw = inception_dict.get("report")
        saved_spec_sha = inception_dict.get("spec_sha256")

        # Step 2: challenge or reuse saved report if spec unchanged
        report: StackChallengeReport
        if saved_report_raw is not None and saved_spec_sha == spec_sha256:
            report = StackChallengeReport.model_validate(saved_report_raw)
        else:
            report = await self.challenger.challenge(project_id, spec, deep=deep)
            inception_dict["report"] = report.model_dump(mode="json")
            inception_dict["spec_sha256"] = spec_sha256
            if saved_spec_sha != spec_sha256:
                inception_dict.pop("forks", None)
                inception_dict.pop("answers", None)

            with self.session_factory() as session:
                p = session.get(Project, project_id)
                if p is not None:
                    curr_s = dict(p.settings_json) if isinstance(p.settings_json, dict) else {}
                    curr_s["inception"] = inception_dict
                    p.settings_json = curr_s
                    session.commit()

        # Step 3: derive forks and mandatory forks
        spec_facts = spec_facts_from(spec)
        normal_forks = derive_forks(assessments=report.assessments, spec_facts=spec_facts, max_forks=4)
        mand_reasons = _detect_mandatory_reasons(report.assessments, report.notes)
        m_forks = mandatory_forks(mand_reasons)
        all_forks = m_forks + normal_forks

        self.decisions.save_forks(project_id, all_forks)
        answers = self.decisions.load_answers(project_id)
        status = resolve_forks(all_forks, answers, mode=mode)

        if status.state == "needs_decision":
            return InceptionResult(
                status="needs_decision",
                report=report,
                pending_forks=status.pending,
                footprint=None,
                adr_keys=(),
                lock_path=None,
                notes=tuple(report.notes),
            )

        # Step 4: When ready, build footprint, generate ADRs and write tech-lock
        quarantine_sizes: dict[str, int | None] = {}
        for a in report.assessments:
            measured_bytes: int | None = None
            for ev in a.footprint.evidence:
                size_match = re.search(r"(\d+)\s*bytes", ev.detail)
                if size_match:
                    measured_bytes = int(size_match.group(1))
                    break
            quarantine_sizes[a.name] = measured_bytes

        footprint_rep = build_footprint(report.assessments, quarantine_sizes)

        # Create ADR-001 tech-stack-selection
        adr_keys: list[str] = []
        adr001_key = self.adrs.next_key(project_id)
        adr001 = AdrDoc(
            key=adr001_key,
            title="Tech Stack Selection",
            status=AdrStatus.PROPOSED,
            date=now.date(),
            enforce=EnforceRules(),
            body_markdown=(
                "## Context\n"
                "Initial technology stack challenge and multi-axis evaluation during inception.\n\n"
                "## Decision\n"
                "Adopt reviewed core architecture with verified components in tech-lock.json.\n\n"
                "## Alternatives rejected\n"
                "Unverified or rejected components identified during stack challenge.\n\n"
                "## Consequences\n"
                "Component versions locked in tech-lock.json under strict supply chain policy.\n\n"
                "## Security implications\n"
                "Vulnerabilities and compatibility risks evaluated across registries."
            ),
        )
        self.adrs.create(project_id, adr001)
        adr_keys.append(adr001.key)

        # Create one ADR per answered non-autonomy fork
        fork_map = {f.id: f for f in all_forks}
        mentioned_names = [a.name for a in report.assessments]

        for ans in status.decisions:
            if ans.fork_id == "autonomy":
                continue
            fork = fork_map.get(ans.fork_id)
            if fork is None:
                continue

            chosen = next((o for o in fork.options if o.id == ans.option_id), fork.options[0])
            rejected = [o for o in fork.options if o.id != ans.option_id]
            next_k = self.adrs.next_key(project_id)

            adr_doc = adr_from_decision(
                key=next_k,
                fork=fork,
                answer=ans,
                chosen=chosen,
                alternatives_rejected=rejected,
                evidence_summary=[],
                mentioned=mentioned_names,
                on=now.date(),
            )
            self.adrs.create(project_id, adr_doc)
            adr_keys.append(adr_doc.key)

        # Build project lock
        mentions: list[TechMention] = []
        for a in report.assessments:
            if self.metadata.pypi(a.name) is not None:
                mentions.append(
                    TechMention(name=a.name, kind="library", ecosystem="pypi", source_quote=a.name)
                )
            elif self.metadata.npm(a.name) is not None:
                mentions.append(
                    TechMention(name=a.name, kind="library", ecosystem="npm", source_quote=a.name)
                )
            else:
                mentions.append(
                    TechMention(name=a.name, kind="library", ecosystem="other", source_quote=a.name)
                )

        ctx = self.context_for(project_id)
        selections: dict[str, Selection] = {}
        for mention in mentions:
            if mention.ecosystem == "pypi":
                proj_meta = self.metadata.pypi(mention.name)
                if proj_meta is not None:
                    vulns = {v: self.metadata.osv("PyPI", mention.name, v) for v in proj_meta.releases}
                    cands = candidates_from_pypi(proj_meta, vulns)
                    selections[mention.name] = select_version(cands, ctx, now)
            elif mention.ecosystem == "npm":
                npm_meta = self.metadata.npm(mention.name)
                if npm_meta is not None:
                    vulns = {v: self.metadata.osv("npm", mention.name, v) for v in npm_meta.versions}
                    cands = candidates_from_npm(npm_meta, vulns)
                    selections[mention.name] = select_version(cands, ctx, now)

        lock, lock_notes = build_project_lock(
            mentions=mentions,
            selections=selections,
            now=now,
            policy_sha256=self.policy_sha256,
        )

        lock_path = self.lock_path_for(project_id)
        write_lock(lock_path, lock)

        all_notes = list(report.notes) + list(lock_notes)
        return InceptionResult(
            status="awaiting_plan_approval",
            report=report,
            pending_forks=(),
            footprint=footprint_rep,
            adr_keys=tuple(adr_keys),
            lock_path=lock_path,
            notes=tuple(all_notes),
        )

    def answer(
        self,
        project_id: str,
        fork_id: str,
        option_id: str,
        *,
        actor: UserActor,
        note: str = "",
    ) -> None:
        """Validate user actor and save answer against stored interview forks."""
        require_user(actor)

        forks = self.decisions.load_forks(project_id)
        fork = next((f for f in forks if f.id == fork_id), None)
        if fork is None:
            raise ValidationFailure(f"Fork {fork_id!r} not found for project {project_id!r}")

        valid_opts = {o.id for o in fork.options}
        if option_id not in valid_opts:
            valid_sorted = sorted(valid_opts)
            raise ValidationFailure(
                f"Invalid option {option_id!r} for fork {fork_id!r}; valid options are {valid_sorted}"
            )

        ans = Answer(fork_id=fork_id, option_id=option_id, answered_by="user", note=note)
        self.decisions.save_answers(project_id, [ans])
