"""Inception stack challenger: technology extraction, multi-axis risk rating, and alternatives."""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import Final, Literal

from pydantic import Field

from app.core.config import LicensePolicy
from app.core.enums import Verdict
from app.core.ids import to_iso_z
from app.core.types import FrozenModel
from app.llm.decomposer import chunk_spec
from app.llm.router import LLMRouter
from app.llm.types import LLMMessage
from app.memory.context_builder import estimate_tokens, fence_untrusted
from app.techintel.dependency_profile import ProfileInput, ProfileResult, build_profile
from app.techintel.flow import DependencyFlow, MetadataSource
from app.techintel.quarantine import Quarantine, QuarantineResult
from app.techintel.resolver import (
    ResolveContext,
    candidates_from_npm,
    candidates_from_pypi,
    select_version,
)

__all__ = [
    "SERVICE_HINTS",
    "Alternatives",
    "AxisAssessment",
    "Evidence",
    "StackAssessment",
    "StackChallengeReport",
    "StackChallenger",
    "TechMention",
    "extract_mentions",
    "gather_evidence",
    "rate_axes",
    "recommend",
]

SERVICE_HINTS: Final[frozenset[str]] = frozenset(
    {
        "redis",
        "postgres",
        "postgresql",
        "mysql",
        "mariadb",
        "mongodb",
        "rabbitmq",
        "kafka",
        "elasticsearch",
        "memcached",
        "docker",
        "kubernetes",
        "celery",
    }
)


RatingLiteral = Literal["LOW", "MEDIUM", "HIGH", "UNKNOWN"]


class TechMention(FrozenModel):
    """Extracted technology candidate from an architecture or requirements specification."""

    name: str
    kind: Literal["language", "framework", "database", "service", "tool", "library"]
    ecosystem: Literal["pypi", "npm", "other"]
    source_quote: str


class TechMentionExtraction(FrozenModel):
    """Payload container for structured LLM extraction of tech mentions."""

    mentions: list[TechMention] = Field(default_factory=list)


class Evidence(FrozenModel):
    """Discrete factual evidence backing an axis assessment rating."""

    kind: str
    detail: str
    source_url: str | None = None


class AxisAssessment(FrozenModel):
    """Evaluation of a single risk axis with deterministic rating and rationale."""

    rating: RatingLiteral
    rationale: str
    evidence: list[Evidence] = Field(default_factory=list)


class StackAssessment(FrozenModel):
    """Comprehensive multi-axis challenge report for a single stack component."""

    name: str
    kind: str
    ops_overhead: AxisAssessment
    windows_compat: AxisAssessment
    attack_surface: AxisAssessment
    footprint: AxisAssessment
    recommendation: Literal["keep", "consider_alternative", "replace"]
    alternatives: list[str] = Field(default_factory=list)
    profile_id: str | None = None


class StackChallengeReport(FrozenModel):
    """Audit report produced by challenging a project technology stack."""

    assessments: list[StackAssessment]
    generated_at: str
    notes: list[str] = Field(default_factory=list)


class Alternatives(FrozenModel):
    """Structured response container for alternative technology recommendations."""

    names: list[str] = Field(default_factory=list, max_length=3)


async def extract_mentions(
    router: LLMRouter,
    project_id: str,
    spec: str,
) -> list[TechMention]:
    """Extract technology mentions using structured LLM inference with anti-hallucination checks."""
    if not spec.strip():
        return []

    tokens = estimate_tokens(spec)
    chunks = [spec] if tokens <= 3000 else chunk_spec(spec, max_tokens=3000)

    raw_mentions: list[TechMention] = []
    for chunk in chunks:
        messages = [
            LLMMessage(
                role="system",
                content=(
                    "You are a technical stack extraction engine. Extract all technologies, "
                    "languages, frameworks, databases, services, tools, and libraries explicitly "
                    "named in the specification chunk. For each mention, extract the exact verbatim quote."
                ),
            ),
            LLMMessage(
                role="user",
                content=(
                    "Extract all technology mentions from the specification chunk below:\n\n"
                    f"{fence_untrusted('spec-chunk', chunk)}"
                ),
            ),
        ]
        result = await router.complete_structured(
            project_id,
            "inception",
            messages,
            TechMentionExtraction,
        )
        raw_mentions.extend(result.mentions)

    spec_norm = " ".join(spec.split()).lower()
    seen_names: set[str] = set()
    filtered: list[TechMention] = []

    for m in raw_mentions:
        quote_norm = " ".join(m.source_quote.split()).lower()
        if not quote_norm or quote_norm not in spec_norm:
            continue

        clean_name = m.name.strip().lower()
        if not clean_name or clean_name in seen_names:
            continue

        seen_names.add(clean_name)
        filtered.append(m)
        if len(filtered) >= 60:
            break

    return filtered


def rate_axes(
    *,
    mention: TechMention,
    profile: ProfileResult | None,
    quarantine: QuarantineResult | None,
    local_desktop_app: bool,
) -> tuple[AxisAssessment, AxisAssessment, AxisAssessment, AxisAssessment]:
    """Rate the four standard risk axes for a single technology mention deterministically."""
    name_lower = mention.name.strip().lower()

    # 1. Operational overhead
    ops_rating: RatingLiteral
    if name_lower in SERVICE_HINTS and local_desktop_app:
        ops_rating = "HIGH"
        ops_rationale = f"service '{mention.name}' requires background daemon/server on local desktop"
        ops_evidence = [Evidence(kind="service_hint", detail=f"{mention.name} is a background service")]
    elif name_lower in SERVICE_HINTS:
        ops_rating = "MEDIUM"
        ops_rationale = f"service '{mention.name}' requires external host or managed service"
        ops_evidence = [Evidence(kind="service_hint", detail=f"{mention.name} is a background service")]
    elif mention.kind in ("library", "framework", "language"):
        ops_rating = "LOW"
        ops_rationale = f"in-process {mention.kind} '{mention.name}' has low operational overhead"
        ops_evidence = [Evidence(kind="in_process", detail=f"{mention.name} runs in-process")]
    else:
        ops_rating = "UNKNOWN"
        ops_rationale = f"unclassified operational overhead for {mention.kind} '{mention.name}'"
        ops_evidence = []
    ops = AxisAssessment(rating=ops_rating, rationale=ops_rationale, evidence=ops_evidence)

    # 2. Windows compatibility
    has_native_build = bool(
        (quarantine is not None and quarantine.native_build_detected)
        or (
            profile is not None
            and (
                profile.profile.get("native_build_required") is True
                or any(
                    "native build" in r.lower()
                    or "binary wheel" in r.lower()
                    or "windows binary" in r.lower()
                    or "no windows" in r.lower()
                    for r in profile.reasons
                )
            )
        )
    )
    has_install_scripts = bool(
        (quarantine is not None and quarantine.install_scripts_detected)
        or (
            profile is not None
            and (
                profile.profile.get("has_install_script") is True
                or any("install script" in r.lower() for r in profile.reasons)
            )
        )
    )

    win_rating: RatingLiteral
    if has_native_build:
        win_rating = "HIGH"
        win_rationale = "native compilation required / no pre-built binary wheel for Windows"
        win_evidence = [Evidence(kind="native_build", detail="native build required / no binary wheel")]
    elif has_install_scripts:
        win_rating = "MEDIUM"
        win_rationale = "custom installation scripts detected"
        win_evidence = [Evidence(kind="install_scripts", detail="install scripts detected")]
    elif quarantine is not None and quarantine.ok:
        win_rating = "LOW"
        win_rationale = "installed and imported cleanly in quarantine on Windows"
        win_evidence = [Evidence(kind="quarantine_ok", detail="package installed cleanly in quarantine")]
    else:
        win_rating = "UNKNOWN"
        win_rationale = "no quarantine or profile evidence available for Windows compatibility"
        win_evidence = []
    win = AxisAssessment(rating=win_rating, rationale=win_rationale, evidence=win_evidence)

    # 3. Attack surface
    att_rating: RatingLiteral
    if profile is None:
        att_rating = "UNKNOWN"
        att_rationale = "no dependency profile available for attack surface evaluation"
        att_evidence = []
    else:
        reasons_lower = " ".join(profile.reasons).lower()
        vulns_list = profile.profile.get("vuln_severities")
        vuln_text = str(vulns_list).upper() if vulns_list else ""
        has_high_vuln = "HIGH" in vuln_text or "CRITICAL" in vuln_text
        has_abandoned = "abandoned" in reasons_lower
        has_typosquat = "typosquat" in reasons_lower

        if has_high_vuln or has_abandoned or has_typosquat:
            att_rating = "HIGH"
            att_rationale = (
                "high attack surface: critical/high vulnerabilities, abandoned status, or typosquat risk"
            )
            att_evidence = [
                Evidence(kind="high_risk", detail=r)
                for r in profile.reasons
                if any(k in r.lower() for k in ("vuln", "abandoned", "typosquat"))
            ] or [Evidence(kind="high_risk", detail="vulnerability or reputation risk")]
        elif profile.verdict == Verdict.REVIEW and (
            "transitive count" in reasons_lower or "single maintainer" in reasons_lower
        ):
            att_rating = "MEDIUM"
            att_rationale = "moderate attack surface: high transitive dependency count or single maintainer"
            att_evidence = [
                Evidence(kind="review_risk", detail=r)
                for r in profile.reasons
                if any(k in r.lower() for k in ("transitive", "maintainer"))
            ] or [Evidence(kind="review_risk", detail="transitive count > 50 or single maintainer")]
        elif profile.verdict == Verdict.APPROVE:
            att_rating = "LOW"
            att_rationale = "low attack surface: clean dependency profile verdict APPROVE"
            att_evidence = [Evidence(kind="profile_verdict", detail="profile verdict is APPROVE")]
        else:
            att_rating = "LOW"
            att_rationale = "clean attack surface: no vulnerability or reputation issues detected"
            att_evidence = []
    attack = AxisAssessment(rating=att_rating, rationale=att_rationale, evidence=att_evidence)

    # 4. Footprint
    foot_rating: RatingLiteral
    if quarantine is None or quarantine.installed_size_bytes is None:
        foot_rating = "UNKNOWN"
        foot_rationale = "package footprint not measured in quarantine"
        foot_evidence = []
    else:
        size = quarantine.installed_size_bytes
        mb = size / (1024 * 1024)
        if size < 10 * 1024 * 1024:
            foot_rating = "LOW"
            foot_rationale = f"installed size {mb:.1f} MB measured in quarantine"
            foot_evidence = [Evidence(kind="quarantine_size", detail=f"{size} bytes (< 10 MB)")]
        elif size < 100 * 1024 * 1024:
            foot_rating = "MEDIUM"
            foot_rationale = f"installed size {mb:.1f} MB measured in quarantine"
            foot_evidence = [Evidence(kind="quarantine_size", detail=f"{size} bytes (< 100 MB)")]
        else:
            foot_rating = "HIGH"
            foot_rationale = f"installed size {mb:.1f} MB measured in quarantine"
            foot_evidence = [Evidence(kind="quarantine_size", detail=f"{size} bytes (>= 100 MB)")]
    foot = AxisAssessment(rating=foot_rating, rationale=foot_rationale, evidence=foot_evidence)

    return ops, win, attack, foot


def recommend(
    ops: AxisAssessment,
    win: AxisAssessment,
    attack: AxisAssessment,
    foot: AxisAssessment,
    profile: ProfileResult | None,
) -> Literal["keep", "consider_alternative", "replace"]:
    """Determine recommendation based on risk axes and profile verdict."""
    is_reject = False
    is_review = False
    if profile is not None:
        verdict_str = profile.verdict.name if hasattr(profile.verdict, "name") else str(profile.verdict)
        if verdict_str == "REJECT":
            is_reject = True
        elif verdict_str == "REVIEW":
            is_review = True

    if is_reject or win.rating == "HIGH" or (ops.rating == "HIGH" and attack.rating == "HIGH"):
        return "replace"

    if any(a.rating == "HIGH" for a in (ops, win, attack, foot)) or is_review:
        return "consider_alternative"

    return "keep"


def gather_evidence(
    *,
    name: str,
    ecosystem: Literal["pypi", "npm"],
    metadata: MetadataSource,
    context: ResolveContext,
    licenses: LicensePolicy,
    popular: Collection[str],
    trusted: Collection[str] = (),
    quarantine: Quarantine | None = None,
    deep: bool = False,
    now: datetime | None = None,
) -> tuple[ProfileResult | None, QuarantineResult | None, str | None]:
    """Gather registry metadata, resolve version, evaluate profile, and optionally run quarantine."""
    current_time = now if now is not None else datetime.now(UTC)

    if ecosystem == "pypi":
        project = metadata.pypi(name)
        if project is None:
            return None, None, f"package '{name}' not found in PyPI registry"
        osv_eco: Literal["PyPI", "npm"] = "PyPI"
        vulns = {v: metadata.osv(osv_eco, name, v) for v in project.releases}
        candidates = candidates_from_pypi(project, vulns)
        repo = metadata.repo_for(project.project_urls)
        maintainers = None
        package = None
    else:
        package = metadata.npm(name)
        if package is None:
            return None, None, f"package '{name}' not found in npm registry"
        osv_eco = "npm"
        vulns = {v: metadata.osv(osv_eco, name, v) for v in package.versions}
        candidates = candidates_from_npm(package, vulns)
        repo_map = {"repository": package.repository_url} if package.repository_url else {}
        repo = metadata.repo_for(repo_map)
        maintainers = package.maintainers

    selection = select_version(candidates, context, current_time)
    if selection.pinned is None:
        rejection_reasons = tuple(r for _, r in selection.rejected_newer) or ("package not pinnable",)
        inp = ProfileInput(
            name=name,
            ecosystem=ecosystem,
            version="unknown",
            license=None,
            latest_release_at=current_time,
            repo=repo,
            maintainers=maintainers,
            vuln_severities=(),
            has_install_script=False,
            native_build_required=any(
                "native build" in r.lower() or "windows binary" in r.lower() or "binary wheel" in r.lower()
                for r in rejection_reasons
            ),
            transitive_count=None,
            selection_notes=selection.notes + rejection_reasons,
            pinnable=False,
        )
        prof_res = build_profile(
            inp,
            licenses=licenses,
            popular=popular,
            trusted=trusted,
            now=current_time,
        )
        return prof_res, None, None

    pinned = selection.pinned
    latest_rel_at = (
        selection.latest_stable.released_at
        if selection.latest_stable and selection.latest_stable.released_at is not None
        else pinned.released_at
    )

    has_install_script = False
    if ecosystem == "npm" and package is not None:
        npm_ver = package.versions.get(pinned.version)
        if npm_ver is not None:
            has_install_script = npm_ver.has_install_script

    tc = metadata.transitive_count(ecosystem, name, pinned.version)

    inp = ProfileInput(
        name=name,
        ecosystem=ecosystem,
        version=pinned.version,
        license=pinned.license,
        latest_release_at=latest_rel_at,
        repo=repo,
        maintainers=maintainers,
        vuln_severities=pinned.vuln_severities,
        has_install_script=has_install_script,
        native_build_required=pinned.native_build_required,
        transitive_count=tc,
        selection_notes=selection.notes,
        pinnable=True,
    )
    prof_res = build_profile(
        inp,
        licenses=licenses,
        popular=popular,
        trusted=trusted,
        now=current_time,
    )

    quar_res: QuarantineResult | None = None
    if deep and quarantine is not None and prof_res.verdict != Verdict.REJECT:
        quar_res = quarantine.run(ecosystem, name, pinned.version)

    return prof_res, quar_res, None


class StackChallenger:
    """Challenges technology stack choices in architecture specifications."""

    def __init__(
        self,
        *,
        router: LLMRouter,
        flow: DependencyFlow,
        metadata: MetadataSource,
        quarantine: Quarantine | None,
        local_desktop_app: bool = True,
    ) -> None:
        self.router = router
        self.flow = flow
        self.metadata = metadata
        self.quarantine = quarantine
        self.local_desktop_app = local_desktop_app

    async def challenge(
        self,
        project_id: str,
        spec: str,
        *,
        deep: bool = False,
    ) -> StackChallengeReport:
        """Analyze spec, rate technology candidates, verify alternatives, and produce challenge report."""
        mentions = await extract_mentions(self.router, project_id, spec)
        assessments: list[StackAssessment] = []
        notes: list[str] = []
        now = datetime.now(UTC)
        context = self.flow.context_for(project_id)
        licenses = self.flow.licenses
        popular = self.flow.popular

        for mention in mentions:
            if mention.ecosystem in ("pypi", "npm"):
                prof, quar, note = gather_evidence(
                    name=mention.name,
                    ecosystem=mention.ecosystem,
                    metadata=self.metadata,
                    context=context,
                    licenses=licenses,
                    popular=popular,
                    quarantine=self.quarantine,
                    deep=deep,
                    now=now,
                )
                if note is not None:
                    notes.append(note)
                ops, win, attack, foot = rate_axes(
                    mention=mention,
                    profile=prof,
                    quarantine=quar,
                    local_desktop_app=self.local_desktop_app,
                )
                rec = recommend(ops, win, attack, foot, prof)
            else:
                ops, _, _, _ = rate_axes(
                    mention=mention,
                    profile=None,
                    quarantine=None,
                    local_desktop_app=self.local_desktop_app,
                )
                win = AxisAssessment(
                    rating="UNKNOWN",
                    rationale=f"no registry data for {mention.name} to evaluate windows compatibility",
                )
                attack = AxisAssessment(
                    rating="UNKNOWN",
                    rationale=f"no registry data for {mention.name} to evaluate attack surface",
                )
                foot = AxisAssessment(
                    rating="UNKNOWN",
                    rationale=f"no registry data for {mention.name} to evaluate footprint",
                )
                rec = recommend(ops, win, attack, foot, None)
                notes.append(f"mention '{mention.name}' ({mention.ecosystem}) has no registry data")
                prof = None

            verified_alts: list[str] = []
            if rec != "keep":
                evidence_summary = (
                    f"Mention: {mention.name} ({mention.kind}, {mention.ecosystem})\n"
                    f"Recommendation: {rec}\n"
                    f"Ops overhead: {ops.rating} - {ops.rationale}\n"
                    f"Windows compat: {win.rating} - {win.rationale}\n"
                    f"Attack surface: {attack.rating} - {attack.rationale}\n"
                    f"Footprint: {foot.rating} - {foot.rationale}"
                )
                messages = [
                    LLMMessage(
                        role="system",
                        content=(
                            "You are a software architecture advisor. Recommend up to 3 alternative packages "
                            "or technologies that solve the same problem with lower risk."
                        ),
                    ),
                    LLMMessage(
                        role="user",
                        content=(
                            "Suggest alternatives for the following technology:\n\n"
                            f"{fence_untrusted('tech-summary', evidence_summary)}"
                        ),
                    ),
                ]
                alt_resp = await self.router.complete_structured(
                    project_id,
                    "inception",
                    messages,
                    Alternatives,
                )

                for candidate_name in alt_resp.names:
                    clean_cand = candidate_name.strip()
                    if not clean_cand:
                        continue
                    if mention.ecosystem in ("pypi", "npm"):
                        alt_prof, _, _ = gather_evidence(
                            name=clean_cand,
                            ecosystem=mention.ecosystem,
                            metadata=self.metadata,
                            context=context,
                            licenses=licenses,
                            popular=popular,
                            quarantine=self.quarantine,
                            deep=False,
                            now=now,
                        )
                        if alt_prof is not None and alt_prof.verdict == Verdict.REJECT:
                            continue
                        verified_alts.append(clean_cand)
                    else:
                        verified_alts.append(clean_cand)

            assessment = StackAssessment(
                name=mention.name,
                kind=mention.kind,
                ops_overhead=ops,
                windows_compat=win,
                attack_surface=attack,
                footprint=foot,
                recommendation=rec,
                alternatives=verified_alts,
                profile_id=None,
            )
            assessments.append(assessment)

        return StackChallengeReport(
            assessments=assessments,
            generated_at=to_iso_z(now),
            notes=notes,
        )
