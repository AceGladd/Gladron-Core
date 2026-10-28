"""Tech lock document builder resolving dependency versions from live registries."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import tomllib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import httpx
import jsonschema

from spikes.techlock.policy import (
    Policy,
    parse_npm_candidates,
    parse_pypi_candidates,
    select_version,
)
from spikes.techlock.registries import (
    RegistryError,
    fetch_eol,
    fetch_github_ref_sha,
    fetch_github_releases,
    fetch_npm,
    fetch_osv,
    fetch_pypi,
    make_client,
)

_DIR = Path(__file__).resolve().parent
SCHEMA_PATH = _DIR / "techlock" / "tech-lock.schema.json"
COMPONENTS_PATH = _DIR / "techlock" / "components.toml"


def _canonical_policy_sha256(policy: Policy) -> str:
    """Compute deterministic SHA-256 hash of canonical policy JSON."""
    payload = {
        "allowed_licenses": sorted(policy.allowed_licenses),
        "allow_prerelease": policy.allow_prerelease,
        "max_severity_allowed": policy.max_severity_allowed,
        "min_release_age_days": policy.min_release_age_days,
        "review_licenses": sorted(policy.review_licenses),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _build_python_component(
    client: httpx.Client,
    comp_id: str,
    kind: str,
    name: str,
    policy: Policy,
    now: datetime,
) -> dict[str, object]:
    sources: list[dict[str, str]] = []
    try:
        fetch_res = fetch_pypi(client, name)
        sources.append(
            {
                "url": fetch_res.url,
                "retrieved_at": fetch_res.retrieved_at,
                "sha256": fetch_res.sha256,
            }
        )
        if fetch_res.status_code != 200 or not isinstance(fetch_res.data, Mapping):
            return _unknown_component(
                comp_id, kind, sources, f"fetch failed: status {fetch_res.status_code}"
            )

        target_python = f"{sys.version_info.major}.{sys.version_info.minor}"
        candidates = parse_pypi_candidates(fetch_res.data, target_python=target_python)
        selection = select_version(candidates, policy, now)

        vulns_list: list[dict[str, object]] = []
        if selection.pinned is not None:
            try:
                osv_res = fetch_osv(
                    client,
                    ecosystem="PyPI",
                    name=name,
                    version=selection.pinned.version,
                )
                sources.append(
                    {
                        "url": osv_res.url,
                        "retrieved_at": osv_res.retrieved_at,
                        "sha256": osv_res.sha256,
                    }
                )
                if osv_res.status_code == 200 and isinstance(osv_res.data, Mapping):
                    raw_vulns = osv_res.data.get("vulns", [])
                    if isinstance(raw_vulns, list):
                        for v in raw_vulns:
                            if isinstance(v, Mapping):
                                v_id = str(v.get("id", ""))
                                v_sev = "HIGH"
                                if (
                                    "database_specific" in v
                                    and isinstance(v["database_specific"], Mapping)
                                ):
                                    v_sev = str(
                                        v["database_specific"].get("severity", "HIGH")
                                    )
                                vulns_list.append(
                                    {
                                        "id": v_id,
                                        "severity": v_sev,
                                        "fixed_in": None,
                                    }
                                )
            except (RegistryError, httpx.HTTPError, ValueError, KeyError) as osv_err:
                sys.stderr.write(f"OSV query notice: {osv_err}\n")

        pinned_ver = selection.pinned.version if selection.pinned else None
        pinned_rel = (
            selection.pinned.released_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            if selection.pinned
            else None
        )
        latest_ver = selection.latest_stable.version if selection.latest_stable else None
        latest_rel = (
            selection.latest_stable.released_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            if selection.latest_stable
            else None
        )
        has_win = selection.pinned.has_windows_artifact if selection.pinned else False
        native_req = selection.pinned.native_build_required if selection.pinned else False
        lic = selection.pinned.license if selection.pinned else None
        rejected = [
            {"version": ver, "reason": reason}
            for ver, reason in selection.rejected_newer
        ]
        decision = "pinned by policy" if selection.pinned else "no eligible release candidate"

        return {
            "id": comp_id,
            "kind": kind,
            "pinned": pinned_ver,
            "pinned_released_at": pinned_rel,
            "latest_stable": latest_ver,
            "latest_released_at": latest_rel,
            "status": selection.status,
            "eol_date": None,
            "vulns": vulns_list,
            "license": lic,
            "windows": {
                "binary_artifact": has_win,
                "native_build_required": native_req,
            },
            "rejected_newer": rejected,
            "sources": sources,
            "decision": decision,
            "adr": None,
        }
    except (RegistryError, httpx.HTTPError, ValueError, KeyError) as exc:
        return _unknown_component(comp_id, kind, sources, f"fetch failed: {exc}")


def _build_npm_component(
    client: httpx.Client,
    comp_id: str,
    kind: str,
    name: str,
    policy: Policy,
    now: datetime,
) -> dict[str, object]:
    sources: list[dict[str, str]] = []
    try:
        fetch_res = fetch_npm(client, name)
        sources.append(
            {
                "url": fetch_res.url,
                "retrieved_at": fetch_res.retrieved_at,
                "sha256": fetch_res.sha256,
            }
        )
        if fetch_res.status_code != 200 or not isinstance(fetch_res.data, Mapping):
            return _unknown_component(
                comp_id, kind, sources, f"fetch failed: status {fetch_res.status_code}"
            )

        candidates = parse_npm_candidates(fetch_res.data)
        selection = select_version(candidates, policy, now)

        vulns_list: list[dict[str, object]] = []
        if selection.pinned is not None:
            try:
                osv_res = fetch_osv(
                    client,
                    ecosystem="npm",
                    name=name,
                    version=selection.pinned.version,
                )
                sources.append(
                    {
                        "url": osv_res.url,
                        "retrieved_at": osv_res.retrieved_at,
                        "sha256": osv_res.sha256,
                    }
                )
                if osv_res.status_code == 200 and isinstance(osv_res.data, Mapping):
                    raw_vulns = osv_res.data.get("vulns", [])
                    if isinstance(raw_vulns, list):
                        for v in raw_vulns:
                            if isinstance(v, Mapping):
                                v_id = str(v.get("id", ""))
                                v_sev = "HIGH"
                                if (
                                    "database_specific" in v
                                    and isinstance(v["database_specific"], Mapping)
                                ):
                                    v_sev = str(
                                        v["database_specific"].get("severity", "HIGH")
                                    )
                                vulns_list.append(
                                    {
                                        "id": v_id,
                                        "severity": v_sev,
                                        "fixed_in": None,
                                    }
                                )
            except (RegistryError, httpx.HTTPError, ValueError, KeyError) as osv_err:
                sys.stderr.write(f"OSV query notice: {osv_err}\n")

        pinned_ver = selection.pinned.version if selection.pinned else None
        pinned_rel = (
            selection.pinned.released_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            if selection.pinned
            else None
        )
        latest_ver = selection.latest_stable.version if selection.latest_stable else None
        latest_rel = (
            selection.latest_stable.released_at.strftime("%Y-%m-%dT%H:%M:%SZ")
            if selection.latest_stable
            else None
        )
        has_win = selection.pinned.has_windows_artifact if selection.pinned else False
        native_req = selection.pinned.native_build_required if selection.pinned else False
        lic = selection.pinned.license if selection.pinned else None
        rejected = [
            {"version": ver, "reason": reason}
            for ver, reason in selection.rejected_newer
        ]
        decision = "pinned by policy" if selection.pinned else "no eligible release candidate"

        return {
            "id": comp_id,
            "kind": kind,
            "pinned": pinned_ver,
            "pinned_released_at": pinned_rel,
            "latest_stable": latest_ver,
            "latest_released_at": latest_rel,
            "status": selection.status,
            "eol_date": None,
            "vulns": vulns_list,
            "license": lic,
            "windows": {
                "binary_artifact": has_win,
                "native_build_required": native_req,
            },
            "rejected_newer": rejected,
            "sources": sources,
            "decision": decision,
            "adr": None,
        }
    except (RegistryError, httpx.HTTPError, ValueError, KeyError) as exc:
        return _unknown_component(comp_id, kind, sources, f"fetch failed: {exc}")


def _build_runtime_component(
    client: httpx.Client,
    comp_id: str,
    kind: str,
    eol_product: str,
    now: datetime,
) -> dict[str, object]:
    sources: list[dict[str, str]] = []
    try:
        fetch_res = fetch_eol(client, eol_product)
        sources.append(
            {
                "url": fetch_res.url,
                "retrieved_at": fetch_res.retrieved_at,
                "sha256": fetch_res.sha256,
            }
        )
        if fetch_res.status_code != 200 or not isinstance(fetch_res.data, list):
            return _unknown_component(
                comp_id, kind, sources, f"fetch failed: status {fetch_res.status_code}"
            )

        now_date_str = now.strftime("%Y-%m-%d")
        chosen: Mapping[str, object] | None = None

        for item in fetch_res.data:
            if isinstance(item, Mapping):
                eol_val = item.get("eol")
                if eol_val is False or (
                    isinstance(eol_val, str) and eol_val >= now_date_str
                ):
                    chosen = item
                    break

        if chosen is None and fetch_res.data:
            first = fetch_res.data[0]
            if isinstance(first, Mapping):
                chosen = first

        if chosen is None:
            return _unknown_component(comp_id, kind, sources, "no runtime cycle found")

        cycle_name = str(chosen.get("cycle", ""))
        latest_ver = str(chosen.get("latest") or cycle_name)
        rel_date = chosen.get("latestReleaseDate") or chosen.get("releaseDate")
        rel_iso = f"{rel_date}T00:00:00Z" if isinstance(rel_date, str) else None
        eol_str = str(chosen.get("eol")) if isinstance(chosen.get("eol"), str) else None
        lic = "PSF-2.0" if eol_product == "python" else "MIT"

        return {
            "id": comp_id,
            "kind": kind,
            "pinned": latest_ver,
            "pinned_released_at": rel_iso,
            "latest_stable": latest_ver,
            "latest_released_at": rel_iso,
            "status": "CURRENT",
            "eol_date": eol_str,
            "vulns": [],
            "license": lic,
            "windows": {
                "binary_artifact": True,
                "native_build_required": False,
            },
            "rejected_newer": [],
            "sources": sources,
            "decision": f"supported runtime cycle {cycle_name}",
            "adr": None,
        }
    except (RegistryError, httpx.HTTPError, ValueError, KeyError) as exc:
        return _unknown_component(comp_id, kind, sources, f"fetch failed: {exc}")


def _build_github_component(
    client: httpx.Client,
    comp_id: str,
    kind: str,
    repo: str,
    policy: Policy,
    now: datetime,
) -> dict[str, object]:
    sources: list[dict[str, str]] = []
    try:
        owner, repo_name = repo.split("/", 1)
        fetch_res = fetch_github_releases(client, owner, repo_name, per_page=15)
        sources.append(
            {
                "url": fetch_res.url,
                "retrieved_at": fetch_res.retrieved_at,
                "sha256": fetch_res.sha256,
            }
        )
        if fetch_res.status_code != 200 or not isinstance(fetch_res.data, list):
            return _unknown_component(
                comp_id, kind, sources, f"fetch failed: status {fetch_res.status_code}"
            )

        releases = [r for r in fetch_res.data if isinstance(r, Mapping)]
        stable_releases = [
            r
            for r in releases
            if not r.get("prerelease", False) and not r.get("draft", False)
        ]

        latest_stable_rel = stable_releases[0] if stable_releases else None
        latest_tag = (
            str(latest_stable_rel.get("tag_name", ""))
            if latest_stable_rel
            else None
        )
        latest_published = (
            str(latest_stable_rel.get("published_at"))
            if latest_stable_rel and latest_stable_rel.get("published_at")
            else None
        )

        eligible_rel: Mapping[str, object] | None = None
        rejected_newer_github: list[dict[str, str]] = []

        now_utc = now if now.tzinfo is not None else now.replace(tzinfo=UTC)

        for r in stable_releases:
            tag = str(r.get("tag_name", ""))
            pub = r.get("published_at")
            age_days = 0
            if isinstance(pub, str) and pub.strip():
                try:
                    dt = datetime.fromisoformat(pub)
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=UTC)
                    age_days = (now_utc - dt).days
                except ValueError:
                    age_days = 0
            if age_days >= policy.min_release_age_days:
                eligible_rel = r
                break
            rejected_newer_github.append(
                {
                    "version": tag,
                    "reason": f"released {age_days} days ago (< {policy.min_release_age_days})",
                }
            )

        pinned_tag = str(eligible_rel.get("tag_name", "")) if eligible_rel else None
        pinned_published = (
            str(eligible_rel.get("published_at"))
            if eligible_rel and eligible_rel.get("published_at")
            else None
        )

        if pinned_tag is None:
            status = "UNKNOWN"
        elif pinned_tag == latest_tag:
            status = "CURRENT"
        else:
            status = "BEHIND_PATCH"

        decision_text = "pinned by policy"
        if kind == "github-action" and pinned_tag:
            try:
                ref_res = fetch_github_ref_sha(client, owner, repo_name, tag=pinned_tag)
                sources.append(
                    {
                        "url": ref_res.url,
                        "retrieved_at": ref_res.retrieved_at,
                        "sha256": ref_res.sha256,
                    }
                )
                if ref_res.status_code == 200 and isinstance(ref_res.data, Mapping):
                    obj = ref_res.data.get("object")
                    if isinstance(obj, Mapping) and "sha" in obj:
                        commit_sha = str(obj["sha"])
                        decision_text = f"sha={commit_sha}"
            except (RegistryError, httpx.HTTPError, ValueError, KeyError) as ref_err:
                sys.stderr.write(f"Action ref notice: {ref_err}\n")

        has_win = False
        if eligible_rel:
            assets = eligible_rel.get("assets", [])
            if isinstance(assets, list):
                for a in assets:
                    if isinstance(a, Mapping):
                        an = str(a.get("name", "")).lower()
                        if any(
                            ext in an
                            for ext in (".exe", ".msi", ".zip", "windows", "win64")
                        ):
                            has_win = True
                            break
        if kind == "github-action":
            has_win = True

        return {
            "id": comp_id,
            "kind": kind,
            "pinned": pinned_tag,
            "pinned_released_at": pinned_published,
            "latest_stable": latest_tag,
            "latest_released_at": latest_published,
            "status": status,
            "eol_date": None,
            "vulns": [],
            "license": None,
            "windows": {
                "binary_artifact": has_win,
                "native_build_required": False,
            },
            "rejected_newer": rejected_newer_github,
            "sources": sources,
            "decision": decision_text,
            "adr": None,
        }
    except (RegistryError, httpx.HTTPError, ValueError, KeyError) as exc:
        return _unknown_component(comp_id, kind, sources, f"fetch failed: {exc}")


def _unknown_component(
    comp_id: str,
    kind: str,
    sources: list[dict[str, str]],
    reason: str,
) -> dict[str, object]:
    return {
        "id": comp_id,
        "kind": kind,
        "pinned": None,
        "pinned_released_at": None,
        "latest_stable": None,
        "latest_released_at": None,
        "status": "UNKNOWN",
        "eol_date": None,
        "vulns": [],
        "license": None,
        "windows": {
            "binary_artifact": False,
            "native_build_required": False,
        },
        "rejected_newer": [],
        "sources": sources,
        "decision": reason,
        "adr": None,
    }


def build_lock(
    client: httpx.Client,
    components: Sequence[Mapping[str, object]],
    policy: Policy,
    now: datetime,
) -> dict[str, object]:
    """Resolve components and produce a validated tech-lock document."""
    now_utc = now if now.tzinfo is not None else now.replace(tzinfo=UTC)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    policy_sha = _canonical_policy_sha256(policy)

    rendered_components: list[dict[str, object]] = []

    for comp in components:
        comp_id = str(comp["id"])
        kind = str(comp["kind"])
        source = str(comp.get("source", "pypi"))
        name = str(comp.get("name") or comp_id)

        if source == "pypi":
            res = _build_python_component(client, comp_id, kind, name, policy, now_utc)
        elif source == "npm":
            res = _build_npm_component(client, comp_id, kind, name, policy, now_utc)
        elif source == "eol":
            eol_product = str(comp.get("eol_product") or name)
            res = _build_runtime_component(client, comp_id, kind, eol_product, now_utc)
        elif source == "github":
            repo = str(comp.get("repo") or name)
            res = _build_github_component(client, comp_id, kind, repo, policy, now_utc)
        else:
            res = _unknown_component(comp_id, kind, [], f"unsupported source: {source}")

        rendered_components.append(res)

    doc: dict[str, object] = {
        "schema": 1,
        "generated_at": now_iso,
        "policy_sha256": policy_sha,
        "components": rendered_components,
    }

    if SCHEMA_PATH.is_file():
        schema_data = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        jsonschema.validate(instance=doc, schema=schema_data)

    return doc


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point for tech lock generation."""
    parser = argparse.ArgumentParser(description="Generate tech-lock.json from registry data.")
    parser.add_argument("--out", default="tech-lock.json", help="Output file path")
    parser.add_argument("--policy", default=None, help="Policy configuration TOML file")
    parser.add_argument("--only", default=None, help="Comma-separated component ids to filter")
    parser.add_argument(
        "--offline-fixtures",
        default=None,
        help="Optional directory containing offline fixture files",
    )
    args = parser.parse_args(argv)

    if not COMPONENTS_PATH.is_file():
        sys.stderr.write(f"Missing inventory file: {COMPONENTS_PATH}\n")
        return 1

    components_data = tomllib.loads(COMPONENTS_PATH.read_text(encoding="utf-8"))
    comp_list = components_data.get("component", [])
    if not isinstance(comp_list, list):
        comp_list = []

    if args.only:
        only_ids = {s.strip() for s in args.only.split(",") if s.strip()}
        comp_list = [c for c in comp_list if isinstance(c, Mapping) and c.get("id") in only_ids]

    policy = Policy()
    if args.policy and Path(args.policy).is_file():
        pol_data = tomllib.loads(Path(args.policy).read_text(encoding="utf-8"))
        supply_chain = pol_data.get("supply_chain")
        if not isinstance(supply_chain, Mapping):
            supply_chain = pol_data
        licenses = pol_data.get("licenses")
        if not isinstance(licenses, Mapping):
            licenses = pol_data

        policy = Policy(
            min_release_age_days=int(supply_chain.get("min_release_age_days", 14)),
            allow_prerelease=bool(supply_chain.get("allow_prerelease", False)),
            max_severity_allowed=str(
                supply_chain.get(
                    "max_vuln_severity",
                    supply_chain.get("max_severity_allowed", "MEDIUM"),
                )
            ),
            allowed_licenses=frozenset(
                licenses.get("allowed", licenses.get("allowed_licenses", []))
            ),
            review_licenses=frozenset(
                licenses.get("review", licenses.get("review_licenses", []))
            ),
        )

    now = datetime.now(UTC)
    client = make_client()

    try:
        doc = build_lock(client, comp_list, policy, now)
    finally:
        client.close()

    out_path = Path(args.out)
    out_dir = out_path.parent
    if str(out_dir) and str(out_dir) != ".":
        out_dir.mkdir(parents=True, exist_ok=True)

    temp_path = out_path.with_suffix(f".tmp_{os.getpid()}_{int(time.time())}")
    try:
        content = json.dumps(doc, indent=2, ensure_ascii=False) + "\n"
        temp_path.write_text(content, encoding="utf-8")
        os.replace(temp_path, out_path)
    finally:
        if temp_path.exists():
            temp_path.unlink()

    return 0


if __name__ == "__main__":
    sys.exit(main())
