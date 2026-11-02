"""Verification pipeline gate G8: Software Bill of Materials (SBOM) and license policy gate."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from app.core.config import LicensePolicy
from app.core.enums import GateId, GateStatus, Severity
from app.core.ids import to_iso_z, utcnow
from app.core.types import Finding, make_fingerprint
from app.memory.brain_store import BrainStore
from app.pipeline.gates.base import Gate, GateContext
from app.pipeline.manifests import Dep, parse_manifest
from app.pipeline.report import GateOutcome
from app.techintel.tech_lock import TechLock

__all__ = [
    "SbomGate",
    "build_sbom",
    "diff_sbom",
    "purl_for",
    "resolved_components",
]

_SPDX_ID_PATTERN: Final[re.Pattern[str]] = re.compile(
    r"^[A-Za-z0-9]+([A-Za-z0-9\-\.\+]*[A-Za-z0-9\+])?$"
)
_REQUIREMENTS_LOCK_RE: Final[re.Pattern[str]] = re.compile(
    r"^([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\s*==\s*([A-Za-z0-9._+-]+)"
)


def _is_spdx_id(lic: str) -> bool:
    """Return True if the license string has valid SPDX identifier syntax."""
    stripped = lic.strip()
    if not stripped or " " in stripped:
        return False
    return _SPDX_ID_PATTERN.match(stripped) is not None


def _lookup_license(tech_lock: TechLock | None, name: str) -> str | None:
    if tech_lock is None:
        return None
    comp = tech_lock.get(name)
    return comp.license if comp is not None else None


def purl_for(dep: Dep, version: str) -> str:
    """Construct a standard Package URL (purl) for a resolved dependency."""
    ver = version.strip()
    if dep.ecosystem == "npm":
        name = dep.name.strip()
        if name.startswith("@") and "/" in name:
            scope, pkg = name[1:].split("/", 1)
            return f"pkg:npm/%40{scope}/{pkg}@{ver}"
        return f"pkg:npm/{name}@{ver}"

    norm_name = re.sub(r"[-_.]+", "-", dep.name).lower()
    return f"pkg:pypi/{norm_name}@{ver}"


def build_sbom(
    *,
    project_name: str,
    commit_sha: str,
    components: Sequence[tuple[Dep, str, str | None]],
    timestamp: str,
) -> dict[str, object]:
    """Generate a deterministic CycloneDX 1.5 JSON SBOM document."""
    deterministic_uuid = uuid.uuid5(uuid.NAMESPACE_DNS, f"{project_name}|{commit_sha}")
    serial_number = f"urn:uuid:{deterministic_uuid}"

    component_entries: list[dict[str, object]] = []
    for dep, version, lic in components:
        purl = purl_for(dep, version)
        entry: dict[str, object] = {
            "type": "library",
            "name": dep.name,
            "version": version,
            "purl": purl,
        }
        if lic is not None and lic.strip():
            lic_val = lic.strip()
            if _is_spdx_id(lic_val):
                entry["licenses"] = [{"license": {"id": lic_val}}]
            else:
                entry["licenses"] = [{"license": {"name": lic_val}}]

        component_entries.append(entry)

    # Sort components deterministically by purl
    component_entries.sort(key=lambda c: str(c["purl"]))

    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "serialNumber": serial_number,
        "metadata": {
            "timestamp": timestamp,
            "tools": [
                {
                    "vendor": "gladron",
                    "name": "gladron_core",
                }
            ],
            "component": {
                "type": "application",
                "name": project_name,
                "version": commit_sha[:12],
            },
        },
        "components": component_entries,
    }


def resolved_components(
    worktree: Path,
    files: Mapping[str, str],
    tech_lock: TechLock | None,
) -> tuple[list[tuple[Dep, str, str | None]], list[str]]:
    """Extract resolved dependencies and detect unpinned entries from manifests and lockfiles."""
    _ = worktree
    resolved: list[tuple[Dep, str, str | None]] = []
    unresolved: list[str] = []

    # Partition manifest files by ecosystem
    py_lock_files: dict[str, str] = {}
    py_manifest_files: dict[str, str] = {}
    npm_lock_files: dict[str, str] = {}
    npm_manifest_files: dict[str, str] = {}

    for path, content in files.items():
        fname = Path(path).name.lower()
        if fname.startswith("requirements") and fname.endswith(".lock"):
            py_lock_files[path] = content
        elif (
            fname.startswith("requirements")
            and (fname.endswith(".txt") or fname.endswith(".in"))
        ) or fname == "pyproject.toml":
            py_manifest_files[path] = content
        elif fname == "package-lock.json":
            npm_lock_files[path] = content
        elif fname == "package.json":
            npm_manifest_files[path] = content

    # 1. Process Python dependencies (prioritize lockfile)
    seen_py: set[str] = set()
    if py_lock_files:
        for p, content in py_lock_files.items():
            for raw_line in content.splitlines():
                line = raw_line.split("#", 1)[0].strip()
                if not line or line.startswith("-"):
                    continue
                # Strip line continuation backslash if present
                line = line.rstrip("\\").strip()
                m = _REQUIREMENTS_LOCK_RE.match(line)
                if m:
                    raw_name = m.group(1)
                    norm_name = re.sub(r"[-_.]+", "-", raw_name).lower()
                    if norm_name in seen_py:
                        continue
                    seen_py.add(norm_name)
                    ver = m.group(2)
                    dep = Dep(name=norm_name, spec=f"=={ver}", ecosystem="pypi", file=p)
                    lic = _lookup_license(tech_lock, norm_name)
                    resolved.append((dep, ver, lic))
    else:
        for p, content in py_manifest_files.items():
            deps = parse_manifest(p, content)
            for d in deps:
                if d.ecosystem != "pypi":
                    continue
                if d.name in seen_py:
                    continue
                spec = d.spec.strip()
                if spec.startswith("=="):
                    ver = spec[2:].strip()
                    seen_py.add(d.name)
                    lic = _lookup_license(tech_lock, d.name)
                    resolved.append((d, ver, lic))
                else:
                    unresolved.append(f"{d.name} ({spec or 'unpinned'}) in {d.file}")

    # 2. Process NPM dependencies (prioritize lockfile)
    seen_npm: set[str] = set()
    if npm_lock_files:
        for p, content in npm_lock_files.items():
            deps = parse_manifest(p, content)
            for d in deps:
                if d.ecosystem != "npm":
                    continue
                if d.name in seen_npm:
                    continue
                seen_npm.add(d.name)
                ver = d.spec.strip()
                lic = _lookup_license(tech_lock, d.name)
                resolved.append((d, ver, lic))
    else:
        for p, content in npm_manifest_files.items():
            deps = parse_manifest(p, content)
            for d in deps:
                if d.ecosystem != "npm":
                    continue
                if d.name in seen_npm:
                    continue
                spec = d.spec.strip()
                # Exact pin in npm has no leading ^, ~, >, <, =
                if re.match(r"^\d+\.\d+\.\d+", spec):
                    seen_npm.add(d.name)
                    lic = _lookup_license(tech_lock, d.name)
                    resolved.append((d, spec, lic))
                else:
                    unresolved.append(f"{d.name} ({spec or 'unpinned'}) in {d.file}")

    return resolved, unresolved


def diff_sbom(
    old: Mapping[str, object] | None,
    new: Mapping[str, object],
) -> dict[str, list[str]]:
    """Compute difference in components between two CycloneDX SBOM documents."""
    raw_new_comps = new.get("components")
    new_comps: list[dict[str, Any]] = (
        [c for c in raw_new_comps if isinstance(c, dict)]
        if isinstance(raw_new_comps, list)
        else []
    )

    if old is None:
        return {
            "added": sorted(str(c.get("purl", "")) for c in new_comps if "purl" in c),
            "removed": [],
            "changed": [],
        }

    raw_old_comps = old.get("components")
    old_comps: list[dict[str, Any]] = (
        [c for c in raw_old_comps if isinstance(c, dict)]
        if isinstance(raw_old_comps, list)
        else []
    )

    old_map: dict[str, tuple[str, str]] = {}
    for c in old_comps:
        purl = str(c.get("purl", ""))
        ver = str(c.get("version", ""))
        base = purl.split("@")[0]
        if base:
            old_map[base] = (purl, ver)

    new_map: dict[str, tuple[str, str]] = {}
    for c in new_comps:
        purl = str(c.get("purl", ""))
        ver = str(c.get("version", ""))
        base = purl.split("@")[0]
        if base:
            new_map[base] = (purl, ver)

    added = [new_map[k][0] for k in sorted(new_map) if k not in old_map]
    removed = [old_map[k][0] for k in sorted(old_map) if k not in new_map]
    changed = [
        f"{k}: {old_map[k][1]}->{new_map[k][1]}"
        for k in sorted(new_map)
        if k in old_map and old_map[k][1] != new_map[k][1]
    ]

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
    }


class SbomGate(Gate):
    """Gate G8: Software Bill of Materials (SBOM) generation and license compliance gate."""

    id: GateId = GateId.G8
    required: bool = True

    def __init__(
        self,
        *,
        licenses: LicensePolicy,
        brain_for: Callable[[str], BrainStore],
        timestamp: Callable[[], str] = lambda: to_iso_z(utcnow()),
    ) -> None:
        self.licenses = licenses
        self.brain_for = brain_for
        self.timestamp = timestamp

    def run(self, ctx: GateContext) -> GateOutcome:
        """Generate CycloneDX SBOM, diff against prior milestone, and enforce license policy."""
        # 1. Discover dependency files present at ctx.head_sha
        manifest_names = (
            "requirements.lock",
            "requirements-dev.lock",
            "requirements.txt",
            "requirements.in",
            "pyproject.toml",
            "package-lock.json",
            "package.json",
        )

        files: dict[str, str] = {}
        for fname in manifest_names:
            content = ctx.git.show_file(ctx.head_sha, fname)
            if content is not None:
                files[fname] = content

        if not files:
            return GateOutcome(
                gate=GateId.G8,
                status=GateStatus.PASSED,
                findings=(),
                duration_ms=0,
                output_excerpt="",
                degraded_reason=None,
                data=MappingProxyType({"skipped": "no dependency files"}),
            )

        # 2. Resolve components and unpinned warnings
        components, unresolved = resolved_components(
            ctx.worktree, files, ctx.tech_lock
        )

        # 3. Build CycloneDX SBOM document
        ts = self.timestamp()
        sbom_doc = build_sbom(
            project_name=ctx.project_id,
            commit_sha=ctx.head_sha,
            components=components,
            timestamp=ts,
        )

        # 4. Save into Brain as canonical JSON with LF
        brain = self.brain_for(ctx.project_id)
        current_sbom_path = f"sbom/mod-{ctx.module.order_index}.json"
        canonical_json = json.dumps(sbom_doc, indent=2, sort_keys=True) + "\n"
        brain.write_text(current_sbom_path, canonical_json, redact=True)

        # 5. Load newest earlier SBOM to compute diff
        old_sbom: dict[str, Any] | None = None
        for order in range(ctx.module.order_index - 1, -1, -1):
            prior_path = f"sbom/mod-{order}.json"
            if brain.exists(prior_path):
                try:
                    old_sbom = json.loads(brain.read_text(prior_path))
                    break
                except Exception as exc:
                    _ = exc

        diff = diff_sbom(old_sbom, sbom_doc)

        # 6. Evaluate findings against license policy
        findings: list[Finding] = []
        allowed_set = {item.upper() for item in self.licenses.allowed}
        review_set = {item.upper() for item in self.licenses.review}

        for dep, version, lic in components:
            if lic is None or not lic.strip():
                msg = f"Component {dep.name}@{version} has unknown license"
                findings.append(
                    Finding(
                        gate=GateId.G8,
                        rule_id="G8_LICENSE_UNKNOWN",
                        severity=Severity.LOW,
                        file=dep.file,
                        line=None,
                        message=msg,
                        evidence="license=None",
                        fingerprint=make_fingerprint(
                            GateId.G8, "G8_LICENSE_UNKNOWN", dep.file, msg
                        ),
                    )
                )
            else:
                lic_upper = lic.strip().upper()
                if lic_upper in allowed_set:
                    continue
                if lic_upper in review_set:
                    msg = f"Component {dep.name}@{version} has license '{lic}' requiring review"
                    findings.append(
                        Finding(
                            gate=GateId.G8,
                            rule_id="G8_LICENSE_REVIEW",
                            severity=Severity.MEDIUM,
                            file=dep.file,
                            line=None,
                            message=msg,
                            evidence=f"license={lic}",
                            fingerprint=make_fingerprint(
                                GateId.G8, "G8_LICENSE_REVIEW", dep.file, msg
                            ),
                        )
                    )
                else:
                    msg = f"Component {dep.name}@{version} has disallowed license '{lic}'"
                    findings.append(
                        Finding(
                            gate=GateId.G8,
                            rule_id="G8_LICENSE_NOT_ALLOWED",
                            severity=Severity.HIGH,
                            file=dep.file,
                            line=None,
                            message=msg,
                            evidence=f"license={lic}",
                            fingerprint=make_fingerprint(
                                GateId.G8, "G8_LICENSE_NOT_ALLOWED", dep.file, msg
                            ),
                        )
                    )

        # 7. Unpinned dependency findings
        for unres in unresolved:
            msg = f"Unpinned dependency: {unres}"
            findings.append(
                Finding(
                    gate=GateId.G8,
                    rule_id="G8_UNPINNED_DEPENDENCY",
                    severity=Severity.MEDIUM,
                    file=unres.split(" in ")[-1] if " in " in unres else "manifest",
                    line=None,
                    message=msg,
                    evidence=unres,
                    fingerprint=make_fingerprint(
                        GateId.G8, "G8_UNPINNED_DEPENDENCY", None, msg
                    ),
                )
            )

        # Determine status: FAILED if blocking HIGH findings exist, else PASSED
        has_blocking = any(f.severity in (Severity.HIGH, Severity.CRITICAL) for f in findings)
        status = GateStatus.FAILED if has_blocking else GateStatus.PASSED

        data: dict[str, object] = {
            "components": len(components),
            "diff": diff,
            "sbom_path": current_sbom_path,
        }

        return GateOutcome(
            gate=GateId.G8,
            status=status,
            findings=tuple(findings),
            duration_ms=0,
            output_excerpt="",
            degraded_reason=None,
            data=MappingProxyType(data),
        )
