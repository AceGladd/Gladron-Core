"""GitHub REST API adapter for repository metadata, releases, and git refs."""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Final

from app.core.errors import ValidationFailure
from app.core.types import FrozenModel
from app.techintel.registries.base import RegistryClient, RegistryError

OWNER_REPO_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9_.-]{1,100}$")
TAG_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z0-9._/+-]{1,100}$")
HEX_40_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40}$")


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


def _validate_owner_repo(owner: str, repo: str) -> None:
    if not isinstance(owner, str) or not OWNER_REPO_RE.fullmatch(owner):
        raise ValidationFailure(f"Invalid repository owner: {owner!r}")
    if not isinstance(repo, str) or not OWNER_REPO_RE.fullmatch(repo):
        raise ValidationFailure(f"Invalid repository name: {repo!r}")


def _validate_tag(tag: str) -> None:
    if not isinstance(tag, str) or not TAG_RE.fullmatch(tag):
        raise ValidationFailure(f"Invalid tag name: {tag!r}")


class RepoInfo(FrozenModel):
    """Metadata describing a GitHub repository."""

    full_name: str
    archived: bool
    pushed_at: datetime | None
    license_spdx: str | None
    stars: int
    default_branch: str | None


class Release(FrozenModel):
    """GitHub release associated with a git tag."""

    tag: str
    published_at: datetime | None
    prerelease: bool
    draft: bool


def fetch_repo(client: RegistryClient, owner: str, repo: str) -> RepoInfo | None:
    """Fetch repository metadata from the GitHub API."""
    _validate_owner_repo(owner, repo)
    url = f"https://api.github.com/repos/{owner}/{repo}"
    fetched = client.get_json(url)
    if fetched.status_code == 404:
        return None
    if not isinstance(fetched.data, Mapping):
        raise RegistryError("wrong top-level type: expected dict")

    data = fetched.data
    full_name = str(data.get("full_name") or f"{owner}/{repo}")
    archived = bool(data.get("archived", False))

    pushed_raw = data.get("pushed_at")
    pushed_at = parse_iso_datetime(str(pushed_raw) if pushed_raw is not None else None)

    stars_raw = data.get("stargazers_count", 0)
    stars = int(stars_raw) if isinstance(stars_raw, (int, float)) else 0

    default_branch = str(data["default_branch"]) if data.get("default_branch") else None

    license_spdx: str | None = None
    lic_raw = data.get("license")
    if isinstance(lic_raw, Mapping):
        spdx = lic_raw.get("spdx_id")
        if isinstance(spdx, str) and spdx.strip() and spdx.strip() != "NOASSERTION":
            license_spdx = spdx.strip()

    return RepoInfo(
        full_name=full_name,
        archived=archived,
        pushed_at=pushed_at,
        license_spdx=license_spdx,
        stars=stars,
        default_branch=default_branch,
    )


def fetch_latest_release(client: RegistryClient, owner: str, repo: str) -> Release | None:
    """Fetch the latest published release for a GitHub repository."""
    _validate_owner_repo(owner, repo)
    url = f"https://api.github.com/repos/{owner}/{repo}/releases/latest"
    fetched = client.get_json(url)
    if fetched.status_code == 404:
        return None
    if not isinstance(fetched.data, Mapping):
        raise RegistryError("wrong top-level type: expected dict")

    data = fetched.data
    tag = str(data.get("tag_name") or "")
    pub_raw = data.get("published_at")
    published_at = parse_iso_datetime(str(pub_raw) if pub_raw is not None else None)
    prerelease = bool(data.get("prerelease", False))
    draft = bool(data.get("draft", False))

    return Release(
        tag=tag,
        published_at=published_at,
        prerelease=prerelease,
        draft=draft,
    )


def fetch_releases(client: RegistryClient, owner: str, repo: str, limit: int = 30) -> list[Release]:
    """Fetch recent releases for a GitHub repository up to the specified limit."""
    _validate_owner_repo(owner, repo)
    url = f"https://api.github.com/repos/{owner}/{repo}/releases?per_page={limit}"
    fetched = client.get_json(url)
    if fetched.status_code == 404:
        return []
    if not isinstance(fetched.data, list):
        raise RegistryError("wrong top-level type: expected list")

    releases: list[Release] = []
    for item in fetched.data:
        if not isinstance(item, Mapping):
            continue
        tag = str(item.get("tag_name") or "")
        pub_raw = item.get("published_at")
        published_at = parse_iso_datetime(str(pub_raw) if pub_raw is not None else None)
        prerelease = bool(item.get("prerelease", False))
        draft = bool(item.get("draft", False))
        releases.append(
            Release(
                tag=tag,
                published_at=published_at,
                prerelease=prerelease,
                draft=draft,
            )
        )
    return releases


def resolve_tag_sha(client: RegistryClient, owner: str, repo: str, tag: str) -> str | None:
    """Resolve a Git tag name to its 40-hex commit SHA, dereferencing annotated tags."""
    _validate_owner_repo(owner, repo)
    _validate_tag(tag)

    url = f"https://api.github.com/repos/{owner}/{repo}/git/ref/tags/{tag}"
    fetched = client.get_json(url)
    if fetched.status_code == 404:
        return None
    if not isinstance(fetched.data, Mapping):
        raise RegistryError("expected dict response for git ref")

    obj = fetched.data.get("object")
    if not isinstance(obj, Mapping):
        raise RegistryError("missing or invalid object in git ref")

    obj_type = str(obj.get("type", ""))
    target_sha = str(obj.get("sha", "")).strip()

    if obj_type == "commit":
        if not HEX_40_RE.fullmatch(target_sha):
            raise RegistryError(f"malformed commit SHA: {target_sha!r}")
        return target_sha.lower()

    if obj_type == "tag":
        if not HEX_40_RE.fullmatch(target_sha):
            raise RegistryError(f"malformed annotated tag SHA: {target_sha!r}")

        deref_url = f"https://api.github.com/repos/{owner}/{repo}/git/tags/{target_sha}"
        deref_fetched = client.get_json(deref_url)
        if deref_fetched.status_code == 404:
            return None
        if not isinstance(deref_fetched.data, Mapping):
            raise RegistryError("expected dict response for tag object")

        deref_obj = deref_fetched.data.get("object")
        if not isinstance(deref_obj, Mapping):
            raise RegistryError("missing or invalid object in dereferenced tag")

        commit_sha = str(deref_obj.get("sha", "")).strip()
        if not HEX_40_RE.fullmatch(commit_sha):
            raise RegistryError(f"malformed dereferenced commit SHA: {commit_sha!r}")
        return commit_sha.lower()

    raise RegistryError(f"unsupported git ref object type: {obj_type!r}")
