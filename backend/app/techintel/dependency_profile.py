"""Dependency risk profiling, typosquat detection, and approval verdicts."""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from app.core.config import LicensePolicy
from app.core.enums import Severity, Verdict
from app.techintel.registries.github import RepoInfo
from app.techintel.resolver import normalize_spdx


def _iso_z(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    dt_utc = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return dt_utc.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def levenshtein(a: str, b: str) -> int:
    """Compute Levenshtein distance between two strings iteratively (O(len·len))."""
    if a == b:
        return 0
    if not a:
        return len(b)
    if not b:
        return len(a)

    prev_row = list(range(len(b) + 1))
    for i, c_a in enumerate(a):
        curr_row = [i + 1] * (len(b) + 1)
        for j, c_b in enumerate(b):
            cost = 0 if c_a == c_b else 1
            curr_row[j + 1] = min(
                curr_row[j] + 1,
                prev_row[j + 1] + 1,
                prev_row[j] + cost,
            )
        prev_row = curr_row
    return prev_row[len(b)]


def normalize_for_typosquat(name: str) -> str:
    """Normalize a package name to detect confusables and typosquat variations.

    Steps:
    1. lower-case
    2. strip leading @scope/
    3. convert '_' and '.' to '-'
    4. map confusables: 1->l, 0->o, rn->m
    5. collapse repeated identical letters/characters to one
    """
    s = name.lower().strip()
    if s.startswith("@") and "/" in s:
        s = s.split("/", 1)[1]
    s = s.replace("_", "-").replace(".", "-")
    s = s.replace("1", "l").replace("0", "o").replace("rn", "m")
    return re.sub(r"(.)\1+", r"\1", s)


def load_popular_names(path: Path | None = None) -> frozenset[str]:
    """Load reference popular package names from popular_names.txt."""
    target_path = path if path is not None else Path(__file__).resolve().parent / "popular_names.txt"
    if not target_path.is_file():
        return frozenset()
    text = target_path.read_text(encoding="utf-8")
    names: set[str] = set()
    for line in text.splitlines():
        cleaned = line.strip().lower()
        if cleaned and not cleaned.startswith("#"):
            names.add(cleaned)
    return frozenset(names)


def typosquat_hits(
    name: str,
    popular: Collection[str],
    trusted: Collection[str],
) -> list[tuple[str, int]]:
    """Find popular packages that the given name suspiciously resembles.

    Returns:
        List of (popular_name, distance) sorted by distance ascending then name ascending.
        Returns empty list if name is equal to a popular name or in trusted collection.
    """
    name_clean = name.strip()
    name_lower = name_clean.lower()
    popular_lower_set = {p.strip().lower() for p in popular}
    trusted_lower_set = {t.strip().lower() for t in trusted}

    if name_lower in popular_lower_set or name_lower in trusted_lower_set:
        return []

    norm_name = normalize_for_typosquat(name_clean)
    hits: dict[str, int] = {}

    for pop in popular:
        pop_clean = pop.strip()
        if not pop_clean:
            continue
        norm_pop = normalize_for_typosquat(pop_clean)
        if norm_name == norm_pop:
            hits[pop_clean] = 0
        else:
            dist = levenshtein(norm_name, norm_pop)
            if dist <= 2 and (pop_clean not in hits or dist < hits[pop_clean]):
                hits[pop_clean] = dist

    return sorted(hits.items(), key=lambda item: (item[1], item[0]))


@dataclass(frozen=True, slots=True)
class ProfileInput:
    """Input parameters describing a proposed dependency candidate."""

    name: str
    ecosystem: Literal["pypi", "npm"]
    version: str | None = None
    license: str | None = None
    latest_release_at: datetime | None = None
    repo: RepoInfo | None = None
    maintainers: int | None = None
    vuln_severities: tuple[Severity, ...] = ()
    has_install_script: bool = False
    native_build_required: bool = False
    transitive_count: int | None = None
    selection_notes: tuple[str, ...] = ()
    pinnable: bool = True

    def __post_init__(self) -> None:
        if self.vuln_severities:
            normalized = tuple(
                Severity(s) if isinstance(s, str) and not isinstance(s, Severity) else s
                for s in self.vuln_severities
            )
            object.__setattr__(self, "vuln_severities", normalized)
        if self.latest_release_at is not None and self.latest_release_at.tzinfo is None:
            object.__setattr__(self, "latest_release_at", self.latest_release_at.replace(tzinfo=UTC))


@dataclass(frozen=True, slots=True)
class ProfileResult:
    """Evaluation result of dependency safety checks and risk profiling."""

    verdict: Verdict
    reasons: tuple[str, ...]
    profile: Mapping[str, object]
    evidence: tuple[Mapping[str, object], ...]


def build_profile(
    inp: ProfileInput,
    *,
    licenses: LicensePolicy,
    popular: Collection[str],
    trusted: Collection[str],
    now: datetime,
    typosquat_check: bool = True,
) -> ProfileResult:
    """Evaluate candidate package safety and generate a Dependency Profile."""
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=UTC)

    reject_reasons: list[str] = []
    review_reasons: list[str] = []
    reject_evidence: list[dict[str, object]] = []
    review_evidence: list[dict[str, object]] = []

    # 1. Pinnable check (REJECT if False)
    if not inp.pinnable:
        reject_reasons.append("not pinnable")
        reject_evidence.append({"kind": "pinnable", "detail": "package is not pinnable by policy"})

    # 2. Vulnerability check (REJECT if HIGH or CRITICAL)
    high_crit = [s for s in inp.vuln_severities if s in (Severity.HIGH, Severity.CRITICAL)]
    if high_crit:
        highest_sev = Severity.CRITICAL if Severity.CRITICAL in high_crit else Severity.HIGH
        reject_reasons.append(f"unfixed vulnerability: {highest_sev.value}")
        reject_evidence.append({
            "kind": "vulnerability",
            "detail": f"unfixed {highest_sev.value} vulnerability",
        })

    # 3. License evaluation (REJECT if not allowed, REVIEW if review list or unknown)
    if inp.license is None or not inp.license.strip():
        review_reasons.append("license unknown")
        review_evidence.append({"kind": "license", "detail": "license unknown"})
    else:
        norm_lic = normalize_spdx(inp.license) or inp.license.strip()
        allowed_set = {item.upper() for item in licenses.allowed}
        review_set = {item.upper() for item in licenses.review}

        in_allowed = False
        in_review = False
        if " OR " in norm_lic:
            branches = [b.strip().strip("()") for b in norm_lic.split(" OR ")]
            norm_branches = [normalize_spdx(b) or b for b in branches]
            if any(b.upper() in allowed_set for b in norm_branches):
                in_allowed = True
            elif any(b.upper() in review_set for b in norm_branches):
                in_review = True
        else:
            clean_name = norm_lic.strip("()")
            if clean_name.upper() in allowed_set:
                in_allowed = True
            elif clean_name.upper() in review_set:
                in_review = True

        if not in_allowed and not in_review:
            reject_reasons.append(f"license not allowed: {inp.license}")
            reject_evidence.append({"kind": "license", "detail": f"license not allowed: {inp.license}"})
        elif in_review:
            review_reasons.append(f"license needs review: {inp.license}")
            review_evidence.append({"kind": "license", "detail": f"license needs review: {inp.license}"})

    # 4. Typosquat check (REJECT if distance <= 1, REVIEW if distance == 2)
    hits: list[tuple[str, int]] = []
    if typosquat_check:
        hits = typosquat_hits(inp.name, popular, trusted)
        for pop, dist in hits:
            if dist <= 1:
                reject_reasons.append(f"typosquat suspicion: {inp.name} ~ {pop} (distance {dist})")
                reject_evidence.append({
                    "kind": "typosquat",
                    "detail": f"{inp.name} ~ {pop} (distance {dist})",
                })

    # 5. Abandoned check (REJECT)
    is_abandoned = False
    if inp.latest_release_at is not None:
        rel_utc = (
            inp.latest_release_at
            if inp.latest_release_at.tzinfo is not None
            else inp.latest_release_at.replace(tzinfo=UTC)
        )
        if (now_utc - rel_utc).days > 365:
            archived = inp.repo is not None and inp.repo.archived
            pushed_old = False
            if inp.repo is not None and inp.repo.pushed_at is not None:
                push_utc = (
                    inp.repo.pushed_at
                    if inp.repo.pushed_at.tzinfo is not None
                    else inp.repo.pushed_at.replace(tzinfo=UTC)
                )
                pushed_old = (now_utc - push_utc).days > 365
            if archived or pushed_old:
                is_abandoned = True

    if is_abandoned and inp.latest_release_at is not None:
        date_str = inp.latest_release_at.strftime("%Y-%m-%d")
        reject_reasons.append(f"abandoned: last release {date_str}")
        reject_evidence.append({"kind": "abandoned", "detail": f"last release {date_str}"})

    # 6. Install script (REVIEW)
    if inp.has_install_script:
        review_reasons.append("has install script")
        review_evidence.append({"kind": "install_script", "detail": "package executes install script"})

    # 7. Native build required (REVIEW)
    if inp.native_build_required:
        review_reasons.append("native build required")
        review_evidence.append({"kind": "native_build", "detail": "native build required"})

    # 8. Typosquat distance == 2 (REVIEW)
    if typosquat_check:
        for pop, dist in hits:
            if dist == 2:
                review_reasons.append(f"typosquat suspicion: {inp.name} ~ {pop} (distance {dist})")
                review_evidence.append({
                    "kind": "typosquat",
                    "detail": f"{inp.name} ~ {pop} (distance {dist})",
                })

    # 9. Transitive count > 50 (REVIEW)
    if inp.transitive_count is not None and inp.transitive_count > 50:
        review_reasons.append(f"high transitive dependency count: {inp.transitive_count}")
        review_evidence.append({
            "kind": "transitive_count",
            "detail": f"transitive count is {inp.transitive_count}",
        })

    # 10. Single maintainer and no repo (REVIEW)
    if inp.maintainers == 1 and inp.repo is None:
        review_reasons.append("single maintainer with no repository")
        review_evidence.append({"kind": "maintainers", "detail": "single maintainer and no repository"})

    # 11. Repo archived without full abandonment (REVIEW)
    if inp.repo is not None and inp.repo.archived and not is_abandoned:
        review_reasons.append("repository archived")
        review_evidence.append({"kind": "repo", "detail": "repository is archived"})

    if reject_reasons:
        verdict = Verdict.REJECT
        reasons = tuple(reject_reasons + review_reasons)
        evidence = tuple(reject_evidence + review_evidence)
    elif review_reasons:
        verdict = Verdict.REVIEW
        reasons = tuple(review_reasons)
        evidence = tuple(review_evidence)
    else:
        verdict = Verdict.APPROVE
        reasons = ()
        evidence = ()

    age_days: int | None = None
    if inp.latest_release_at is not None:
        rel_utc = (
            inp.latest_release_at
            if inp.latest_release_at.tzinfo is not None
            else inp.latest_release_at.replace(tzinfo=UTC)
        )
        age_days = (now_utc - rel_utc).days

    repo_info: dict[str, object] | None = None
    if inp.repo is not None:
        repo_info = {
            "full_name": inp.repo.full_name,
            "archived": inp.repo.archived,
            "pushed_at": _iso_z(inp.repo.pushed_at),
            "license_spdx": inp.repo.license_spdx,
            "stars": inp.repo.stars,
            "default_branch": inp.repo.default_branch,
        }

    profile: dict[str, object] = {
        "name": inp.name,
        "ecosystem": inp.ecosystem,
        "version": inp.version,
        "license": inp.license,
        "latest_release_at": _iso_z(inp.latest_release_at),
        "repo": repo_info,
        "maintainers": inp.maintainers,
        "vuln_severities": [
            s.value if isinstance(s, Severity) else str(s)
            for s in inp.vuln_severities
        ],
        "has_install_script": inp.has_install_script,
        "native_build_required": inp.native_build_required,
        "transitive_count": inp.transitive_count,
        "selection_notes": list(inp.selection_notes),
        "pinnable": inp.pinnable,
        "age_days": age_days,
    }

    return ProfileResult(
        verdict=verdict,
        reasons=reasons,
        profile=profile,
        evidence=evidence,
    )
