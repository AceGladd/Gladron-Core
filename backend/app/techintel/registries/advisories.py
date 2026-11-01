"""Advisories, vulnerability lookup via OSV, and EOL cycle tracking."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Final, Literal

from app.core.enums import Severity
from app.core.errors import ValidationFailure
from app.core.types import FrozenModel
from app.techintel.registries.base import RegistryClient, RegistryError, validate_name

PRODUCT_RE: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9.-]{1,50}$")


def _parse_date(val: object) -> date | None:
    if isinstance(val, date) and not isinstance(val, datetime):
        return val
    if isinstance(val, datetime):
        return val.date()
    if isinstance(val, str) and val.strip():
        try:
            return date.fromisoformat(val.strip()[:10])
        except (ValueError, TypeError):
            return None
    return None


class OsvVuln(FrozenModel):
    """Vulnerability record retrieved from the OSV database."""

    id: str
    severity: Severity
    fixed_in: list[str]
    summary: str


class EolCycle(FrozenModel):
    """End-of-life cycle and support lifecycle data for a technology product."""

    cycle: str
    eol: date | None
    eol_passed: bool
    latest: str | None = None
    release_date: date | None = None


def _extract_cvss_score(entry: object) -> float | None:
    if not isinstance(entry, Mapping):
        return None
    entry_type = str(entry.get("type", "")).upper()
    if entry_type and "CVSS" in entry_type and "V3" not in entry_type:
        return None
    for key in ("score", "base_score", "baseScore"):
        val = entry.get(key)
        if isinstance(val, (int, float)):
            return float(val)
        if isinstance(val, str):
            try:
                return float(val)
            except ValueError:
                continue
    return None


def map_osv_severity(raw_vuln: Mapping[str, object]) -> Severity:
    """Map raw OSV vulnerability dictionary to a canonical Severity enum."""
    # 1. database_specific.severity
    db_spec = raw_vuln.get("database_specific")
    if isinstance(db_spec, Mapping):
        raw_sev = db_spec.get("severity")
        if isinstance(raw_sev, str):
            s = raw_sev.strip().upper()
            if s == "LOW":
                return Severity.LOW
            if s in ("MODERATE", "MEDIUM"):
                return Severity.MEDIUM
            if s == "HIGH":
                return Severity.HIGH
            if s == "CRITICAL":
                return Severity.CRITICAL

    # 2. CVSS v3 base score fallback in severity[]
    severity_list = raw_vuln.get("severity")
    if isinstance(severity_list, list):
        scores: list[float] = []
        for item in severity_list:
            sc = _extract_cvss_score(item)
            if sc is not None:
                scores.append(sc)
        if scores:
            max_score = max(scores)
            if max_score >= 9.0:
                return Severity.CRITICAL
            if max_score >= 7.0:
                return Severity.HIGH
            if max_score >= 4.0:
                return Severity.MEDIUM
            return Severity.LOW

    # 3. Default severity
    return Severity.MEDIUM


def query_osv(
    client: RegistryClient,
    ecosystem: Literal["PyPI", "npm"],
    name: str,
    version: str,
) -> list[OsvVuln]:
    """Query OSV vulnerability database for package vulnerabilities."""
    validate_name(name)
    url = "https://api.osv.dev/v1/query"
    json_body = {
        "package": {
            "name": name,
            "ecosystem": ecosystem,
        },
        "version": version,
    }
    fetched = client.get_json(url, method="POST", json_body=json_body)
    if fetched.status_code == 404:
        return []
    if not isinstance(fetched.data, Mapping):
        return []

    vulns_raw = fetched.data.get("vulns")
    if not isinstance(vulns_raw, list):
        return []

    results: list[OsvVuln] = []
    for item in vulns_raw:
        if not isinstance(item, Mapping):
            continue

        vuln_id = str(item.get("id") or "")
        summary = str(item.get("summary") or item.get("details") or "")
        severity = map_osv_severity(item)

        fixed_versions: list[str] = []
        affected = item.get("affected")
        if isinstance(affected, list):
            for aff in affected:
                if not isinstance(aff, Mapping):
                    continue
                ranges = aff.get("ranges")
                if isinstance(ranges, list):
                    for rng in ranges:
                        if not isinstance(rng, Mapping):
                            continue
                        events = rng.get("events")
                        if isinstance(events, list):
                            for ev in events:
                                if not isinstance(ev, Mapping):
                                    continue
                                fixed_val = ev.get("fixed")
                                if isinstance(fixed_val, str) and fixed_val.strip():
                                    cleaned = fixed_val.strip()
                                    if cleaned not in fixed_versions:
                                        fixed_versions.append(cleaned)

        results.append(
            OsvVuln(
                id=vuln_id,
                severity=severity,
                fixed_in=fixed_versions,
                summary=summary,
            )
        )
    return results


def fetch_eol(client: RegistryClient, product: str, today: date) -> list[EolCycle]:
    """Fetch product support and end-of-life cycles from endoflife.date."""
    if not isinstance(product, str) or not PRODUCT_RE.fullmatch(product):
        raise ValidationFailure(f"Invalid product name: {product!r}")

    url = f"https://endoflife.date/api/{product}.json"
    fetched = client.get_json(url)
    if fetched.status_code == 404:
        return []
    if not isinstance(fetched.data, list):
        raise RegistryError("wrong top-level type: expected list")

    cycles: list[EolCycle] = []
    for item in fetched.data:
        if not isinstance(item, Mapping):
            continue

        cycle_str = str(item.get("cycle") or "")
        raw_eol = item.get("eol")
        eol_date: date | None = None
        eol_passed: bool = False

        if raw_eol is False:
            eol_date = None
            eol_passed = False
        elif raw_eol is True:
            eol_date = None
            eol_passed = True
        elif isinstance(raw_eol, str):
            parsed = _parse_date(raw_eol)
            if parsed is not None:
                eol_date = parsed
                eol_passed = parsed <= today
            else:
                eol_date = None
                eol_passed = False
        elif isinstance(raw_eol, date):
            eol_date = raw_eol
            eol_passed = raw_eol <= today

        release_date = _parse_date(item.get("releaseDate") or item.get("release_date"))
        latest = str(item["latest"]) if item.get("latest") is not None else None

        cycles.append(
            EolCycle(
                cycle=cycle_str,
                eol=eol_date,
                eol_passed=eol_passed,
                latest=latest,
                release_date=release_date,
            )
        )

    return cycles


def newest_supported_cycle(cycles: Sequence[EolCycle]) -> EolCycle | None:
    """Pick the newest cycle that is not past its end-of-life date."""
    supported = [c for c in cycles if not c.eol_passed]
    if not supported:
        return None
    if any(c.release_date is not None for c in supported):
        return max(
            supported,
            key=lambda c: c.release_date if c.release_date is not None else date.min,
        )
    return supported[0]
