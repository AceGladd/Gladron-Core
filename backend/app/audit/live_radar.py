"""Live multi-ecosystem dependency version & OSV.dev security advisory enrichment for Tech Radar."""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Final
from urllib.parse import quote

import httpx
from packaging.version import InvalidVersion, Version

from app.audit.phase_a import DependencyItem, DependencyStatus

_CACHE_TTL_S: Final[float] = 3600.0
_MAX_LIVE_DEPS: Final[int] = 60
_VER_CLEAN_RE: Final[re.Pattern[str]] = re.compile(r"([0-9]+(?:\.[0-9]+){0,3})")

_OSV_ECOSYSTEM_MAP: Final[dict[str, str]] = {
    "npm": "npm",
    "pypi": "PyPI",
    "crates.io": "crates.io",
    "nuget": "NuGet",
    "go": "Go",
}


def _default_radar_cache_dir() -> Path:
    local = os.environ.get("LOCALAPPDATA", "")
    base = Path(local) if local else (Path.home() / ".gladron-local")
    return base / "Gladron" / "cache" / "radar"


def _extract_version(raw: str | None) -> str | None:
    if not raw:
        return None
    m = _VER_CLEAN_RE.search(raw.strip())
    return m.group(1) if m else None


def _compare_versions(
    current_raw: str | None,
    latest_raw: str | None,
    advisories: Sequence[str],
) -> DependencyStatus:
    if advisories:
        return "security_advisory"
    if not latest_raw:
        return "unverified"
    cur_str = _extract_version(current_raw)
    lat_str = _extract_version(latest_raw)
    if not cur_str or not lat_str:
        return "unverified"
    try:
        cur = Version(cur_str)
        lat = Version(lat_str)
    except InvalidVersion:
        return "unverified"
    if cur >= lat:
        return "up_to_date"
    if lat.major > cur.major:
        return "major"
    if lat.minor > cur.minor:
        return "minor"
    return "patch"


def _cache_read(cache_dir: Path, key: str) -> object | None:
    h = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
    path = cache_dir / f"{h}.json"
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            ts = float(raw.get("ts", 0.0))
            if time.time() - ts < _CACHE_TTL_S:
                return raw.get("value")
    except (OSError, ValueError, TypeError):
        return None
    return None


def _cache_write(cache_dir: Path, key: str, value: object) -> None:
    try:
        cache_dir.mkdir(parents=True, exist_ok=True)
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        path = cache_dir / f"{h}.json"
        tmp = cache_dir / f".{h}.tmp.{os.getpid()}"
        tmp.write_text(json.dumps({"ts": time.time(), "value": value}), encoding="utf-8", newline="\n")
        tmp.replace(path)
    except OSError:
        return


def _fetch_latest_version(
    client: httpx.Client,
    ecosystem: str,
    name: str,
    cache_dir: Path,
) -> str | None:
    cache_key = f"ver:{ecosystem}:{name}"
    cached = _cache_read(cache_dir, cache_key)
    if isinstance(cached, str):
        return cached

    url: str | None = None
    if ecosystem == "npm":
        url = f"https://registry.npmjs.org/{quote(name, safe='@/')}/latest"
    elif ecosystem == "pypi":
        url = f"https://pypi.org/pypi/{quote(name, safe='')}/json"
    elif ecosystem == "crates.io":
        url = f"https://crates.io/api/v1/crates/{quote(name, safe='')}"
    elif ecosystem == "nuget":
        url = f"https://api.nuget.org/v3-flatcontainer/{quote(name.lower(), safe='')}/index.json"
    else:
        return None

    try:
        resp = client.get(url, headers={"User-Agent": "gladron-core/2.1", "Accept": "application/json"})
        if resp.status_code != 200:
            return None
        data: object = resp.json()
    except (httpx.HTTPError, ValueError):
        return None

    latest: str | None = None
    if not isinstance(data, dict):
        return None
    if ecosystem == "npm":
        v = data.get("version")
        latest = v if isinstance(v, str) else None
    elif ecosystem == "pypi":
        info = data.get("info")
        if isinstance(info, dict) and isinstance(info.get("version"), str):
            latest = str(info["version"])
    elif ecosystem == "crates.io":
        crate = data.get("crate")
        if isinstance(crate, dict):
            v = crate.get("max_stable_version") or crate.get("newest_version")
            latest = str(v) if isinstance(v, str) else None
    elif ecosystem == "nuget":
        vers = data.get("versions")
        if isinstance(vers, list) and vers:
            stable = [str(v) for v in vers if isinstance(v, str) and "-" not in v]
            latest = stable[-1] if stable else str(vers[-1])

    if latest:
        _cache_write(cache_dir, cache_key, latest)
    return latest


def _query_osv_batch(
    client: httpx.Client,
    deps: Sequence[DependencyItem],
    cache_dir: Path,
) -> dict[tuple[str, str, str], list[str]]:
    """Query OSV.dev batch endpoint for known advisories on pinned dependency versions."""
    queries: list[dict[str, object]] = []
    keys: list[tuple[str, str, str]] = []
    out: dict[tuple[str, str, str], list[str]] = {}

    for dep in deps:
        osv_eco = _OSV_ECOSYSTEM_MAP.get(dep.ecosystem)
        ver = _extract_version(dep.current_version)
        if not osv_eco or not ver:
            continue
        k = (dep.ecosystem, dep.name, ver)
        if k in out:
            continue
        cached = _cache_read(cache_dir, f"osv:{osv_eco}:{dep.name}:{ver}")
        if isinstance(cached, list):
            out[k] = [str(x) for x in cached if isinstance(x, str)]
            continue
        queries.append({"package": {"name": dep.name, "ecosystem": osv_eco}, "version": ver})
        keys.append(k)
        out[k] = []

    if not queries:
        return out

    try:
        resp = client.post(
            "https://api.osv.dev/v1/querybatch",
            json={"queries": queries},
            headers={"User-Agent": "gladron-core/2.1", "Content-Type": "application/json"},
        )
        if resp.status_code != 200:
            return out
        payload: object = resp.json()
    except (httpx.HTTPError, ValueError):
        return out

    if not isinstance(payload, dict):
        return out
    results = payload.get("results")
    if not isinstance(results, list):
        return out

    for key, entry in zip(keys, results, strict=False):
        adv_ids: list[str] = []
        if isinstance(entry, dict) and isinstance(entry.get("vulns"), list):
            adv_ids.extend(
                v["id"]
                for v in entry["vulns"][:5]
                if isinstance(v, dict) and isinstance(v.get("id"), str)
            )
        out[key] = adv_ids
        osv_eco = _OSV_ECOSYSTEM_MAP.get(key[0], key[0])
        _cache_write(cache_dir, f"osv:{osv_eco}:{key[1]}:{key[2]}", adv_ids)

    return out


def enrich_dependencies_live(
    deps: Sequence[DependencyItem],
    *,
    cache_dir: Path | None = None,
    timeout_s: float = 5.0,
    client: httpx.Client | None = None,
) -> tuple[list[DependencyItem], bool]:
    """Enrich parsed dependencies with live registry latest versions and OSV.dev CVEs."""
    if not deps:
        return [], True

    cdir = cache_dir or _default_radar_cache_dir()
    owns_client = client is None
    http = client or httpx.Client(timeout=timeout_s, follow_redirects=True)
    any_resolved = False

    try:
        unique_pairs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        for d in deps:
            pair = (d.ecosystem, d.name)
            if pair not in seen:
                seen.add(pair)
                unique_pairs.append(pair)
            if len(unique_pairs) >= _MAX_LIVE_DEPS:
                break

        latest_map: dict[tuple[str, str], str | None] = {}
        with ThreadPoolExecutor(max_workers=8) as pool:
            futs = {
                pair: pool.submit(_fetch_latest_version, http, pair[0], pair[1], cdir)
                for pair in unique_pairs
            }
            for pair, fut in futs.items():
                try:
                    val = fut.result(timeout=timeout_s + 2.0)
                    latest_map[pair] = val
                    if val is not None:
                        any_resolved = True
                except Exception:
                    latest_map[pair] = None

        advisories_map = _query_osv_batch(http, deps[:_MAX_LIVE_DEPS], cdir)
        if any(advisories_map.values()):
            any_resolved = True

        enriched: list[DependencyItem] = []
        for dep in deps:
            latest = latest_map.get((dep.ecosystem, dep.name))
            ver = _extract_version(dep.current_version)
            advs = advisories_map.get((dep.ecosystem, dep.name, ver or ""), [])
            status = _compare_versions(dep.current_version, latest, advs)
            enriched.append(
                dep.model_copy(
                    update={
                        "latest_stable": latest,
                        "advisories": advs,
                        "status": status,
                    }
                )
            )
        return enriched, any_resolved
    finally:
        if owns_client:
            http.close()
