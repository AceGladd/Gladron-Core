"""Dependency candidate resolution, policy evaluation, and upgrade classification."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

from app.core.config import LicensePolicy, SupplyChainPolicy
from app.core.enums import Severity
from app.core.errors import ValidationFailure
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.npm import NpmPackage
from app.techintel.registries.pypi import PypiProject

SEVERITY_ORDER: Final[dict[Severity, int]] = {
    Severity.INFO: 1,
    Severity.LOW: 2,
    Severity.MEDIUM: 3,
    Severity.HIGH: 4,
    Severity.CRITICAL: 5,
}

SEVERITY_STR_ORDER: Final[dict[str, int]] = {
    "NONE": 0,
    "INFO": 1,
    "LOW": 2,
    "MEDIUM": 3,
    "MODERATE": 3,
    "HIGH": 4,
    "CRITICAL": 5,
}

SPDX_ALIASES: Final[dict[str, str]] = {
    "mit": "MIT",
    "mit license": "MIT",
    "apache 2.0": "Apache-2.0",
    "apache-2.0": "Apache-2.0",
    "apache 2": "Apache-2.0",
    "apache software license": "Apache-2.0",
    "apache license 2.0": "Apache-2.0",
    "apache license, version 2.0": "Apache-2.0",
    "bsd": "BSD-3-Clause",
    "bsd license": "BSD-3-Clause",
    "bsd-3-clause": "BSD-3-Clause",
    "bsd-2-clause": "BSD-2-Clause",
    "psf": "PSF-2.0",
    "psf license": "PSF-2.0",
    "psf-2.0": "PSF-2.0",
    "python software foundation license": "PSF-2.0",
    "isc": "ISC",
    "isc license": "ISC",
    "isc license (iscl)": "ISC",
    "mpl 2.0": "MPL-2.0",
    "mpl-2.0": "MPL-2.0",
    "mozilla public license 2.0 (mpl 2.0)": "MPL-2.0",
    "lgplv3": "LGPL-3.0",
    "lgplv3+": "LGPL-3.0",
    "gnu lesser general public license v3 or later (lgplv3+)": "LGPL-3.0",
    "lgpl-3.0": "LGPL-3.0",
    "lgpl-2.1-or-later": "LGPL-2.1",
    "lgpl-2.1": "LGPL-2.1",
    "mit-cmu": "MIT",
    "hpnd": "MIT",
}


def _severity_rank(sev: Severity | str) -> int:
    if isinstance(sev, Severity):
        return SEVERITY_ORDER.get(sev, 0)
    return SEVERITY_STR_ORDER.get(str(sev).upper(), 0)


def _to_severity(val: Severity | str) -> Severity:
    if isinstance(val, Severity):
        return val
    upper = str(val).upper()
    if upper == "MODERATE":
        return Severity.MEDIUM
    return Severity(upper)


def normalize_spdx(raw: str | None, classifiers: Sequence[str] = ()) -> str | None:
    """Normalize raw license string or fallback classifiers into a standard SPDX identifier."""
    if isinstance(raw, str) and raw.strip():
        stripped = raw.strip()
        if len(stripped) <= 64:
            lower = stripped.lower()
            if lower in SPDX_ALIASES:
                return SPDX_ALIASES[lower]
            if " OR " in stripped:
                branches = [b.strip() for b in stripped.split(" OR ")]
                norm_branches = [SPDX_ALIASES.get(b.lower(), b) for b in branches]
                return " OR ".join(norm_branches)
            return stripped

    for classifier in classifiers:
        if "License :: OSI Approved ::" in classifier:
            name = classifier.split("License :: OSI Approved ::", 1)[1].strip()
            return SPDX_ALIASES.get(name.lower(), name)
        if "License ::" in classifier:
            name = classifier.split("License ::", 1)[1].strip()
            lower = name.lower()
            if lower in SPDX_ALIASES:
                return SPDX_ALIASES[lower]

    return None


def is_license_allowed(spdx: str | None, policy: LicensePolicy | object) -> bool:
    """Check whether a license identifier is allowed under the given policy."""
    if spdx is None:
        return True

    if isinstance(policy, LicensePolicy):
        all_allowed = {item.upper() for item in policy.allowed} | {item.upper() for item in policy.review}
    elif hasattr(policy, "allowed_licenses") and hasattr(policy, "review_licenses"):
        allowed_seq = policy.allowed_licenses
        review_seq = policy.review_licenses
        all_allowed = {str(item).upper() for item in allowed_seq} | {str(item).upper() for item in review_seq}
    else:
        return True

    if not all_allowed:
        return True

    clean_spdx = spdx.strip("()")
    if " OR " in clean_spdx:
        branches = [b.strip().strip("()") for b in clean_spdx.split(" OR ")]
        for b in branches:
            norm_b = normalize_spdx(b)
            if (norm_b is not None and norm_b.upper() in all_allowed) or b.upper() in all_allowed:
                return True
        return False

    norm = normalize_spdx(clean_spdx)
    return (norm is not None and norm.upper() in all_allowed) or clean_spdx.upper() in all_allowed


def _evaluate_license(
    lic: str | None,
    licenses: LicensePolicy,
) -> tuple[bool, str | None]:
    """Evaluate candidate license against LicensePolicy.

    Returns:
        (is_allowed, note_if_pinned). If not allowed, returns (False, None).
    """
    if lic is None or not lic.strip():
        return True, "license unknown"

    norm_id = normalize_spdx(lic) or lic.strip()
    allowed_set = {item.upper() for item in licenses.allowed}
    review_set = {item.upper() for item in licenses.review}

    if not allowed_set and not review_set:
        return True, None

    if " OR " in norm_id:
        branches = [b.strip().strip("()") for b in norm_id.split(" OR ")]
        norm_branches = [normalize_spdx(b) or b for b in branches]
        if any(b.upper() in allowed_set for b in norm_branches):
            return True, None
        if any(b.upper() in review_set for b in norm_branches):
            return True, f"license needs review: {norm_id}"
        return False, None

    clean_name = norm_id.strip("()")
    if clean_name.upper() in allowed_set:
        return True, None
    if clean_name.upper() in review_set:
        return True, f"license needs review: {norm_id}"
    return False, None


@dataclass(frozen=True, slots=True)
class Candidate:
    """Release candidate evaluated against supply chain policy."""

    version: str
    released_at: datetime | None
    yanked: bool
    has_windows_artifact: bool
    native_build_required: bool
    license: str | None
    vuln_severities: tuple[Severity, ...] = ()
    eol: bool = False
    requires_python: str | None = None
    deprecated: bool = False

    def __post_init__(self) -> None:
        if self.vuln_severities:
            normalized = tuple(
                _to_severity(s)
                for s in self.vuln_severities
            )
            object.__setattr__(self, "vuln_severities", normalized)
        if self.released_at is not None and self.released_at.tzinfo is None:
            object.__setattr__(self, "released_at", self.released_at.replace(tzinfo=UTC))


@dataclass(frozen=True, slots=True)
class ResolveContext:
    """Context holding policy configuration and target runtime environment."""

    policy: SupplyChainPolicy
    licenses: LicensePolicy
    python_version: str | None = None


@dataclass(frozen=True, slots=True)
class Selection:
    """Outcome of version resolution and policy checks."""

    pinned: Candidate | None
    latest_stable: Candidate | None
    rejected_newer: tuple[tuple[str, str], ...]
    status: str
    needs_decision: bool = False
    notes: tuple[str, ...] = ()


def candidates_from_pypi(
    project: PypiProject,
    vulns_by_version: Mapping[str, Sequence[OsvVuln]],
    eol: bool = False,
) -> list[Candidate]:
    """Build candidate list from a PyPI project model."""
    candidates: list[Candidate] = []
    for ver_str, rel in project.releases.items():
        vulns = vulns_by_version.get(ver_str, ())
        vuln_sevs = tuple(v.severity for v in vulns)
        cand = Candidate(
            version=ver_str,
            released_at=rel.released_at,
            yanked=rel.yanked,
            has_windows_artifact=rel.has_windows_artifact,
            native_build_required=rel.native_build_required,
            license=project.license,
            vuln_severities=vuln_sevs,
            eol=eol,
            requires_python=rel.requires_python,
            deprecated=False,
        )
        candidates.append(cand)
    return candidates


def candidates_from_npm(
    package: NpmPackage,
    vulns_by_version: Mapping[str, Sequence[OsvVuln]],
) -> list[Candidate]:
    """Build candidate list from an NPM package model."""
    candidates: list[Candidate] = []
    for ver_str, ver_obj in package.versions.items():
        vulns = vulns_by_version.get(ver_str, ())
        vuln_sevs = tuple(v.severity for v in vulns)
        cand = Candidate(
            version=ver_str,
            released_at=ver_obj.released_at,
            yanked=False,
            has_windows_artifact=not ver_obj.native_build_required,
            native_build_required=ver_obj.native_build_required,
            license=ver_obj.license,
            vuln_severities=vuln_sevs,
            eol=False,
            requires_python=None,
            deprecated=ver_obj.deprecated,
        )
        candidates.append(cand)
    return candidates


def _check_candidate(
    ver: Version,
    cand: Candidate,
    context: ResolveContext,
    now_utc: datetime,
) -> str | None:
    """Check a single candidate against policy criteria in strictly defined order.

    Returns:
        First failure reason string, or None if the candidate passes all criteria.
    """
    if cand.yanked:
        return "yanked"

    if not context.policy.allow_prerelease and ver.is_prerelease:
        return "pre-release"

    if cand.released_at is None:
        return "release date unknown"
    rel_utc = (
        cand.released_at
        if cand.released_at.tzinfo is not None
        else cand.released_at.replace(tzinfo=UTC)
    )
    age_days = (now_utc - rel_utc).days
    if age_days < context.policy.min_release_age_days:
        return f"released {age_days} days ago (< {context.policy.min_release_age_days})"

    max_allowed_rank = _severity_rank(context.policy.max_vuln_severity)
    offending = [s for s in cand.vuln_severities if _severity_rank(s) > max_allowed_rank]
    if offending:
        highest_sev = max(offending, key=_severity_rank)
        sev_str = highest_sev.value if isinstance(highest_sev, Severity) else str(highest_sev).upper()
        return f"vulnerable: {sev_str}"

    if not cand.has_windows_artifact:
        return "no windows binary"
    if cand.native_build_required:
        return "native build required"

    lic_allowed, _ = _evaluate_license(cand.license, context.licenses)
    if not lic_allowed:
        return "license not allowed"

    if cand.eol:
        return "end of life"

    if (
        context.python_version is not None
        and cand.requires_python is not None
        and cand.requires_python.strip()
    ):
        try:
            spec = SpecifierSet(cand.requires_python)
            py_ver = Version(context.python_version)
            if py_ver not in spec:
                return f"requires python {cand.requires_python.strip()}"
        except (InvalidSpecifier, InvalidVersion):
            _spec_eval_failed = True

    if cand.deprecated:
        return "deprecated"

    return None


def select_version(
    candidates: Sequence[Candidate],
    context: ResolveContext,
    now: datetime,
    *,
    current_pinned: str | None = None,
) -> Selection:
    """Select the best candidate version according to policy rules and criteria order."""
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=UTC)

    valid_candidates: list[tuple[Version, int, Candidate]] = []
    notes: list[str] = []

    for idx, cand in enumerate(candidates):
        try:
            ver = Version(cand.version)
            valid_candidates.append((ver, idx, cand))
        except InvalidVersion:
            notes.append(f"unparsable version: {cand.version}")

    valid_candidates.sort(key=lambda item: (item[0], -item[1]), reverse=True)

    if not valid_candidates:
        return Selection(
            pinned=None,
            latest_stable=None,
            rejected_newer=(),
            status="UNKNOWN",
            needs_decision=False,
            notes=tuple(notes),
        )

    latest_stable: Candidate | None = None
    for ver, _idx, cand in valid_candidates:
        if not ver.is_prerelease and not cand.yanked:
            latest_stable = cand
            break

    pinned: Candidate | None = None
    rejected_newer: list[tuple[str, str]] = []

    for ver, _idx, cand in valid_candidates:
        reason = _check_candidate(ver, cand, context, now_utc)
        if reason is None:
            pinned = cand
            break
        rejected_newer.append((cand.version, reason))

    if pinned is not None:
        _, lic_note = _evaluate_license(pinned.license, context.licenses)
        if lic_note is not None:
            notes.append(lic_note)

    if pinned is None or latest_stable is None:
        status = "UNKNOWN"
    elif pinned.version == latest_stable.version:
        status = "CURRENT"
    else:
        p_rel = Version(pinned.version).release
        l_rel = Version(latest_stable.version).release
        max_len = max(len(p_rel), len(l_rel))
        p_padded = p_rel + (0,) * (max_len - len(p_rel))
        l_padded = l_rel + (0,) * (max_len - len(l_rel))

        diff_idx = -1
        for idx in range(max_len):
            if p_padded[idx] != l_padded[idx]:
                diff_idx = idx
                break

        if diff_idx == 0:
            status = "BEHIND_MAJOR"
        elif diff_idx == 1:
            status = "BEHIND_MINOR"
        else:
            status = "BEHIND_PATCH"

    needs_decision = False
    if current_pinned is not None and pinned is not None:
        try:
            if classify_update(current_pinned, pinned.version) == "MAJOR":
                needs_decision = True
        except (InvalidVersion, ValidationFailure):
            needs_decision = False

    return Selection(
        pinned=pinned,
        latest_stable=latest_stable,
        rejected_newer=tuple(rejected_newer),
        status=status,
        needs_decision=needs_decision,
        notes=tuple(notes),
    )


def classify_update(old: str, new: str) -> Literal["PATCH", "MINOR", "MAJOR"]:
    """Classify the magnitude of a version bump between old and new version strings."""
    try:
        v_old = Version(old)
        v_new = Version(new)
    except InvalidVersion as err:
        raise ValidationFailure(f"Invalid version string in classify_update: {err}") from err

    p_old = v_old.release
    p_new = v_new.release
    max_len = max(len(p_old), len(p_new))
    p_old_pad = p_old + (0,) * (max_len - len(p_old))
    p_new_pad = p_new + (0,) * (max_len - len(p_new))

    for idx in range(max_len):
        if p_old_pad[idx] != p_new_pad[idx]:
            if idx == 0:
                return "MAJOR"
            if idx == 1:
                return "MINOR"
            return "PATCH"

    return "PATCH"


def eligible_upgrade(selection: Selection, current_pinned: str | None) -> Candidate | None:
    """Return the pinned candidate only if strictly newer than current_pinned."""
    if selection.pinned is None:
        return None
    if current_pinned is None:
        return selection.pinned

    try:
        pin_ver = Version(selection.pinned.version)
        cur_ver = Version(current_pinned)
        if pin_ver > cur_ver:
            return selection.pinned
        return None
    except InvalidVersion:
        return None
