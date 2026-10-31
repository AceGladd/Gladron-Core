"""PyPI registry metadata adapter and parser."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Final

from pydantic import Field

from app.core.types import FrozenModel
from app.techintel.registries.base import RegistryClient, RegistryError, validate_name

CLASSIFIER_LICENSE_MAP: Final[dict[str, str]] = {
    "MIT License": "MIT",
    "Apache Software License": "Apache-2.0",
    "BSD License": "BSD-3-Clause",
}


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


class PypiFile(FrozenModel):
    """Artifact file associated with a package release on PyPI."""

    filename: str
    packagetype: str
    upload_time: datetime | None = None
    yanked: bool = False
    sha256: str | None = None
    requires_python: str | None = None

    @property
    def is_wheel(self) -> bool:
        return self.filename.lower().endswith(".whl")

    @property
    def platform_tag(self) -> str:
        if not self.is_wheel:
            return ""
        stem = self.filename[:-4] if self.filename.lower().endswith(".whl") else self.filename
        parts = stem.split("-")
        return parts[-1] if parts else ""

    @property
    def is_windows_or_pure(self) -> bool:
        if not self.is_wheel:
            return False
        tag = self.platform_tag.lower()
        return tag == "any" or "win_amd64" in tag or "win32" in tag


class PypiRelease(FrozenModel):
    """Specific version release containing one or more artifact files."""

    version: str
    files: list[PypiFile] = Field(default_factory=list)

    @property
    def released_at(self) -> datetime | None:
        times = [f.upload_time for f in self.files if f.upload_time is not None]
        return min(times) if times else None

    @property
    def yanked(self) -> bool:
        return bool(self.files and all(f.yanked for f in self.files))

    @property
    def has_windows_artifact(self) -> bool:
        return any(f.is_windows_or_pure for f in self.files)

    @property
    def native_build_required(self) -> bool:
        return not self.has_windows_artifact

    @property
    def requires_python(self) -> str | None:
        for f in self.files:
            if f.requires_python and f.requires_python.strip():
                return f.requires_python.strip()
        return None


class PypiProject(FrozenModel):
    """Project-level metadata and release history from PyPI."""

    name: str
    summary: str | None = None
    license: str | None = None
    license_note: str | None = None
    project_urls: dict[str, str] = Field(default_factory=dict)
    releases: dict[str, PypiRelease] = Field(default_factory=dict)
    latest: str | None = None
    author: str | None = None


def parse_pypi(data: object) -> PypiProject:
    """Parse PyPI JSON API payload into a PypiProject model."""
    if not isinstance(data, dict):
        raise RegistryError("wrong top-level type: expected dict")

    info_raw = data.get("info")
    if info_raw is None:
        info: dict[str, object] = {}
    elif isinstance(info_raw, dict):
        info = {str(k): v for k, v in info_raw.items()}
    else:
        raise RegistryError("info must be a dict")

    name = str(info.get("name") or "")
    summary = str(info["summary"]) if isinstance(info.get("summary"), str) else None
    author = str(info["author"]) if isinstance(info.get("author"), str) else None
    latest = str(info["version"]) if isinstance(info.get("version"), str) else None

    urls_raw = info.get("project_urls")
    project_urls: dict[str, str] = (
        {str(k): str(v) for k, v in urls_raw.items() if isinstance(k, str) and isinstance(v, str)}
        if isinstance(urls_raw, dict)
        else {}
    )

    # License determination: license_expression -> license -> classifiers
    license_val: str | None = None
    license_note: str | None = None
    raw_expression = info.get("license_expression")
    if isinstance(raw_expression, str) and raw_expression.strip():
        license_val = raw_expression.strip()
    else:
        raw_lic = info.get("license")
        if isinstance(raw_lic, str) and raw_lic.strip():
            license_val = raw_lic.strip()
        else:
            classifiers = info.get("classifiers")
            if isinstance(classifiers, list):
                for c in classifiers:
                    if isinstance(c, str) and c.startswith("License :: OSI Approved :: "):
                        suffix = c.split("License :: OSI Approved :: ", 1)[1].strip()
                        license_val = CLASSIFIER_LICENSE_MAP.get(suffix, suffix)
                        license_note = "approximate from classifier"
                        break

    releases_raw = data.get("releases")
    releases: dict[str, PypiRelease] = {}
    if releases_raw is None:
        releases_raw = {}
    elif not isinstance(releases_raw, dict):
        raise RegistryError("releases must be a dict")

    for ver_key, files_raw in releases_raw.items():
        ver_str = str(ver_key)
        parsed_files: list[PypiFile] = []
        if isinstance(files_raw, list):
            for item in files_raw:
                if not isinstance(item, dict):
                    continue
                filename = str(item.get("filename") or "")
                packagetype = str(item.get("packagetype") or "")
                upload_raw = item.get("upload_time_iso_8601") or item.get("upload_time")
                upload_time = parse_iso_datetime(str(upload_raw) if upload_raw is not None else None)
                yanked = bool(item.get("yanked", False))
                sha256: str | None = None
                digests = item.get("digests")
                if isinstance(digests, dict) and isinstance(digests.get("sha256"), str):
                    sha256 = digests["sha256"]
                req_py = item.get("requires_python")
                requires_python = str(req_py) if isinstance(req_py, str) else None
                parsed_files.append(
                    PypiFile(
                        filename=filename,
                        packagetype=packagetype,
                        upload_time=upload_time,
                        yanked=yanked,
                        sha256=sha256,
                        requires_python=requires_python,
                    )
                )
        releases[ver_str] = PypiRelease(version=ver_str, files=parsed_files)

    return PypiProject(
        name=name,
        summary=summary,
        license=license_val,
        license_note=license_note,
        project_urls=project_urls,
        releases=releases,
        latest=latest,
        author=author,
    )


def fetch_pypi(client: RegistryClient, name: str) -> PypiProject | None:
    """Fetch and parse package metadata from PyPI."""
    validate_name(name)
    url = f"https://pypi.org/pypi/{name}/json"
    fetched = client.get_json(url)
    if fetched.status_code == 404:
        return None
    return parse_pypi(fetched.data)
