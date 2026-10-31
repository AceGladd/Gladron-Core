"""NPM registry metadata adapter and parser."""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import Field

from app.core.types import FrozenModel
from app.techintel.registries.base import RegistryClient, RegistryError, validate_name


def parse_iso_datetime(value: str | None) -> datetime | None:
    """Parse an ISO-8601 UTC timestamp string safely into a datetime."""
    if not value or not isinstance(value, str):
        return None
    val = value.strip()
    if not val:
        return None
    try:
        if val.endswith("Z"):
            val = val[:-1] + "+00:00"
        dt = datetime.fromisoformat(val)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (ValueError, TypeError):
        return None


class NpmVersion(FrozenModel):
    """Metadata for a specific released version of an npm package."""

    version: str
    released_at: datetime | None = None
    deprecated: bool = False
    has_install_script: bool = False
    gypfile: bool = False
    license: str | None = None
    engines: dict[str, str] = Field(default_factory=dict)
    dependency_count: int = 0

    @property
    def native_build_required(self) -> bool:
        return bool(self.gypfile or self.has_install_script)


class NpmPackage(FrozenModel):
    """Top-level package document from the npm registry."""

    name: str
    versions: dict[str, NpmVersion] = Field(default_factory=dict)
    latest: str | None = None
    maintainers: int = 0
    repository_url: str | None = None


def parse_npm(data: object) -> NpmPackage:
    """Parse npm registry JSON payload into an NpmPackage model."""
    if not isinstance(data, dict):
        raise RegistryError("wrong top-level type: expected dict")

    name = str(data.get("name") or "")

    dist_tags = data.get("dist-tags")
    latest = str(dist_tags.get("latest")) if isinstance(dist_tags, dict) and dist_tags.get("latest") else None

    maintainers_raw = data.get("maintainers")
    maintainers = len(maintainers_raw) if isinstance(maintainers_raw, list) else 0

    repo_raw = data.get("repository")
    repository_url: str | None = None
    if isinstance(repo_raw, str):
        repository_url = repo_raw.strip() or None
    elif isinstance(repo_raw, dict) and isinstance(repo_raw.get("url"), str):
        repository_url = repo_raw["url"].strip() or None

    time_raw = data.get("time")
    time_map: dict[str, str] = (
        {str(k): str(v) for k, v in time_raw.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(time_raw, dict)
        else {}
    )

    versions_raw = data.get("versions")
    versions: dict[str, NpmVersion] = {}
    if isinstance(versions_raw, dict):
        for ver_key, ver_data in versions_raw.items():
            ver_str = str(ver_key)
            if not isinstance(ver_data, dict):
                continue

            deprecated = bool(ver_data.get("deprecated"))
            gypfile = bool(ver_data.get("gypfile", False))

            scripts = ver_data.get("scripts")
            has_install_script = (
                isinstance(scripts, dict)
                and any(k in scripts for k in ("preinstall", "install", "postinstall"))
            )

            lic_raw = ver_data.get("license")
            lic_val: str | None = None
            if isinstance(lic_raw, str):
                lic_val = lic_raw.strip() or None
            elif isinstance(lic_raw, dict) and isinstance(lic_raw.get("type"), str):
                lic_val = lic_raw["type"].strip() or None

            engines_raw = ver_data.get("engines")
            engines: dict[str, str] = {}
            if isinstance(engines_raw, dict):
                engines = {str(k): str(v) for k, v in engines_raw.items() if isinstance(v, str)}

            deps_raw = ver_data.get("dependencies")
            dependency_count = len(deps_raw) if isinstance(deps_raw, dict) else 0

            released_at = parse_iso_datetime(time_map.get(ver_str))

            versions[ver_str] = NpmVersion(
                version=ver_str,
                released_at=released_at,
                deprecated=deprecated,
                has_install_script=has_install_script,
                gypfile=gypfile,
                license=lic_val,
                engines=engines,
                dependency_count=dependency_count,
            )

    return NpmPackage(
        name=name,
        versions=versions,
        latest=latest,
        maintainers=maintainers,
        repository_url=repository_url,
    )


def fetch_npm(client: RegistryClient, name: str) -> NpmPackage | None:
    """Fetch and parse package metadata from the npm registry."""
    validate_name(name)
    encoded_name = name.replace("/", "%2F")
    url = f"https://registry.npmjs.org/{encoded_name}"
    fetched = client.get_json(url)
    if fetched.status_code == 404:
        return None
    return parse_npm(fetched.data)
