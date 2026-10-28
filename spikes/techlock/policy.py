"""Version selection policy, candidate parsing, and license evaluation for Gladron tech lock."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

SEVERITY_ORDER: dict[str, int] = {
    "NONE": 0,
    "INFO": 1,
    "LOW": 2,
    "MEDIUM": 3,
    "HIGH": 4,
    "CRITICAL": 5,
}

SPDX_ALIASES: dict[str, str] = {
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


@dataclass(frozen=True)
class Policy:
    """Dependency selection policy settings."""

    min_release_age_days: int = 14
    allow_prerelease: bool = False
    max_severity_allowed: str = "MEDIUM"
    allowed_licenses: frozenset[str] = frozenset()
    review_licenses: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Candidate:
    """A release candidate evaluated against policy rules."""

    version: str
    released_at: datetime
    yanked: bool
    has_windows_artifact: bool
    native_build_required: bool
    license: str | None
    vuln_severities: tuple[str, ...]
    eol: bool


@dataclass(frozen=True)
class Selection:
    """Result of selecting a pinned version among candidate releases."""

    pinned: Candidate | None
    latest_stable: Candidate | None
    rejected_newer: list[tuple[str, str]]
    status: str


def normalize_spdx(raw: str | None, classifiers: Sequence[str] = ()) -> str | None:
    """Normalize raw license string or fallback classifiers into standard SPDX identifier."""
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


def is_license_allowed(spdx: str | None, policy: Policy) -> bool:
    """Check whether license identifier is allowed under given policy."""
    if spdx is None:
        return True

    all_allowed = policy.allowed_licenses | policy.review_licenses
    if not all_allowed:
        return True

    clean_spdx = spdx.strip("()")
    if " OR " in clean_spdx:
        branches = [b.strip().strip("()") for b in clean_spdx.split(" OR ")]
        return any(b in all_allowed for b in branches)

    return clean_spdx in all_allowed


def parse_pypi_candidates(
    pypi_json: Mapping[str, object],
    *,
    target_python: str = "3.11",
) -> list[Candidate]:
    """Parse PyPI JSON payload into evaluated Candidate objects for target Python."""
    info = pypi_json.get("info")
    if not isinstance(info, Mapping):
        info = {}

    lic_expr = info.get("license_expression")
    raw_lic = info.get("license")
    classifiers = info.get("classifiers")
    classifiers_seq = (
        list(classifiers)
        if isinstance(classifiers, Sequence) and not isinstance(classifiers, (str, bytes))
        else []
    )

    if isinstance(lic_expr, str) and lic_expr.strip():
        pkg_license = normalize_spdx(lic_expr, classifiers_seq)
    elif isinstance(raw_lic, str) and raw_lic.strip() and len(raw_lic.strip()) <= 64:
        pkg_license = normalize_spdx(raw_lic, classifiers_seq)
    else:
        pkg_license = normalize_spdx(None, classifiers_seq)

    releases = pypi_json.get("releases")
    if not isinstance(releases, Mapping):
        return []

    candidates: list[Candidate] = []
    target_ver = Version(target_python)
    clean_tp = target_python.replace(".", "")
    py_tag = f"cp{clean_tp}"

    for ver_str, files_obj in releases.items():
        if not isinstance(files_obj, list) or not files_obj:
            continue

        files: list[Mapping[str, object]] = [f for f in files_obj if isinstance(f, Mapping)]
        if not files:
            continue

        non_yanked_files = [f for f in files if not f.get("yanked", False)]
        if non_yanked_files:
            all_exclude = True
            for f in non_yanked_files:
                req_py = f.get("requires_python")
                if not isinstance(req_py, str) or not req_py.strip():
                    all_exclude = False
                    break
                try:
                    spec = SpecifierSet(req_py)
                    if target_ver in spec:
                        all_exclude = False
                        break
                except (InvalidSpecifier, ValueError):
                    all_exclude = False
                    break
            if all_exclude:
                continue

        all_yanked = all(bool(f.get("yanked", False)) for f in files)

        earliest_dt: datetime | None = None
        has_win = False
        has_wheel = False

        for f in files:
            time_str = f.get("upload_time_iso_8601") or f.get("upload_time")
            if isinstance(time_str, str) and time_str.strip():
                try:
                    clean_ts = time_str.replace("Z", "+00:00")
                    dt = datetime.fromisoformat(clean_ts)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    if earliest_dt is None or dt < earliest_dt:
                        earliest_dt = dt
                except ValueError:
                    earliest_dt = earliest_dt or datetime.min.replace(tzinfo=UTC)

            fn = str(f.get("filename", "")).lower()
            if fn.endswith(".whl"):
                has_wheel = True
                if (
                    "py3-none-any" in fn
                    or fn.endswith("-any.whl")
                    or "abi3-win_amd64.whl" in fn
                    or (
                        ("-win_amd64.whl" in fn or fn.endswith("_win_amd64.whl"))
                        and (py_tag in fn or "py3" in fn)
                    )
                ):
                    has_win = True

        if earliest_dt is None:
            earliest_dt = datetime.min.replace(tzinfo=UTC)

        native_req = not has_wheel

        candidates.append(
            Candidate(
                version=str(ver_str),
                released_at=earliest_dt,
                yanked=all_yanked,
                has_windows_artifact=has_win,
                native_build_required=native_req,
                license=pkg_license,
                vuln_severities=(),
                eol=False,
            )
        )

    return candidates


def parse_npm_candidates(npm_json: Mapping[str, object]) -> list[Candidate]:
    """Parse npm registry JSON payload into evaluated Candidate objects."""
    versions = npm_json.get("versions")
    time_map = npm_json.get("time")
    if not isinstance(versions, Mapping):
        return []
    if not isinstance(time_map, Mapping):
        time_map = {}

    candidates: list[Candidate] = []

    for ver_str, manifest in versions.items():
        if not isinstance(manifest, Mapping):
            continue

        time_str = time_map.get(ver_str)
        dt: datetime | None = None
        if isinstance(time_str, str) and time_str.strip():
            try:
                clean_ts = time_str.replace("Z", "+00:00")
                parsed_dt = datetime.fromisoformat(clean_ts)
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=UTC)
                dt = parsed_dt
            except ValueError:
                dt = datetime.min.replace(tzinfo=UTC)
        if dt is None:
            dt = datetime.min.replace(tzinfo=UTC)

        raw_lic = manifest.get("license")
        if isinstance(raw_lic, Mapping):
            raw_lic = raw_lic.get("type")
        spdx = normalize_spdx(str(raw_lic)) if raw_lic is not None else None

        yanked = bool(manifest.get("deprecated") or manifest.get("yanked", False))

        gyp = bool(manifest.get("gypfile", False))
        scripts = manifest.get("scripts")
        has_native_scripts = False
        if isinstance(scripts, Mapping):
            has_native_scripts = any(
                s in scripts for s in ("install", "preinstall", "postinstall")
            )
        native_req = gyp or has_native_scripts
        has_win = not native_req

        candidates.append(
            Candidate(
                version=str(ver_str),
                released_at=dt,
                yanked=yanked,
                has_windows_artifact=has_win,
                native_build_required=native_req,
                license=spdx,
                vuln_severities=(),
                eol=False,
            )
        )

    return candidates


def select_version(
    candidates: Sequence[Candidate],
    policy: Policy,
    now: datetime,
) -> Selection:
    """Select the best candidate version according to policy criteria."""
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=UTC)

    parsed_candidates: list[tuple[Version, Candidate]] = []
    for cand in candidates:
        try:
            ver = Version(cand.version)
            parsed_candidates.append((ver, cand))
        except InvalidVersion:
            continue

    parsed_candidates.sort(key=lambda item: item[0], reverse=True)

    if not parsed_candidates:
        return Selection(pinned=None, latest_stable=None, rejected_newer=[], status="UNKNOWN")

    latest_stable: Candidate | None = None
    for ver, cand in parsed_candidates:
        if not ver.is_prerelease and not cand.yanked:
            latest_stable = cand
            break

    def get_failure_reason(ver: Version, cand: Candidate) -> str | None:
        if cand.yanked:
            return "yanked"
        if not policy.allow_prerelease and ver.is_prerelease:
            return "pre-release"

        rel_utc = (
            cand.released_at
            if cand.released_at.tzinfo is not None
            else cand.released_at.replace(tzinfo=UTC)
        )
        age_days = (now_utc - rel_utc).days
        if age_days < policy.min_release_age_days:
            return f"released {age_days} days ago (< {policy.min_release_age_days})"

        max_allowed_weight = SEVERITY_ORDER.get(policy.max_severity_allowed.upper(), 3)
        offending_severities = [
            s.upper()
            for s in cand.vuln_severities
            if SEVERITY_ORDER.get(s.upper(), 0) > max_allowed_weight
        ]
        if offending_severities:
            highest_sev = max(offending_severities, key=lambda s: SEVERITY_ORDER.get(s, 0))
            return f"vulnerable: {highest_sev}"

        if not cand.has_windows_artifact or cand.native_build_required:
            return "no windows binary"

        if not is_license_allowed(cand.license, policy):
            return "license not allowed"

        if cand.eol:
            return "end of life"

        return None

    pinned: Candidate | None = None
    rejected_newer: list[tuple[str, str]] = []

    for ver, cand in parsed_candidates:
        reason = get_failure_reason(ver, cand)
        if reason is None:
            pinned = cand
            break
        rejected_newer.append((cand.version, reason))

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

    return Selection(
        pinned=pinned,
        latest_stable=latest_stable,
        rejected_newer=rejected_newer,
        status=status,
    )
