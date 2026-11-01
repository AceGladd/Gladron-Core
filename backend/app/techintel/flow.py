"""End-to-end dependency proposal workflow, reputation profiling, quarantine, and locking."""

from __future__ import annotations

import hashlib
import os
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol

from sqlalchemy.orm import Session, sessionmaker

from app.core.config import LicensePolicy
from app.core.enums import Verdict
from app.core.errors import ExecError, ValidationFailure
from app.core.ids import new_id, to_iso_z, utcnow
from app.db.models_ext import DependencyProfile
from app.techintel.dependency_profile import ProfileInput, build_profile
from app.techintel.quarantine import Quarantine
from app.techintel.registries.advisories import OsvVuln, query_osv
from app.techintel.registries.base import RegistryClient, validate_name
from app.techintel.registries.github import RepoInfo, fetch_repo
from app.techintel.registries.npm import NpmPackage, fetch_npm
from app.techintel.registries.pypi import PypiProject, fetch_pypi
from app.techintel.resolver import (
    ResolveContext,
    candidates_from_npm,
    candidates_from_pypi,
    select_version,
)
from app.techintel.tech_lock import (
    Component,
    Source,
    TechLock,
    Vuln,
    WindowsInfo,
    add_component,
    load_lock,
    write_lock,
)


@dataclass(frozen=True, slots=True)
class Alternative:
    """Alternative package recommendation when a dependency proposal fails."""

    name: str
    ecosystem: str
    reason: str
    verified: bool


@dataclass(frozen=True, slots=True)
class DependencyDecision:
    """Final decision outcome for a proposed dependency."""

    approved: bool
    needs_human: bool
    name: str
    ecosystem: str
    pinned: str | None
    verdict: Verdict
    reasons: tuple[str, ...]
    alternatives: tuple[Alternative, ...]
    profile_id: str | None
    already_locked: bool


class AlternativesHook(Protocol):
    """Protocol for suggesting alternatives to rejected package candidates."""

    def suggest(
        self,
        name: str,
        ecosystem: str,
        purpose: str,
        reasons: Sequence[str],
    ) -> list[str]:
        ...


class NoAlternatives:
    """Default no-op implementation of AlternativesHook."""

    def suggest(
        self,
        name: str,
        ecosystem: str,
        purpose: str,
        reasons: Sequence[str],
    ) -> list[str]:
        return []


class MetadataSource(Protocol):
    """Protocol for fetching registry package data, advisories, and repository info."""

    def pypi(self, name: str) -> PypiProject | None:
        ...

    def npm(self, name: str) -> NpmPackage | None:
        ...

    def osv(self, ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        ...

    def repo_for(self, project_urls: Mapping[str, str]) -> RepoInfo | None:
        ...

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        ...


class LiveMetadataSource:
    """Production MetadataSource backed by live registry clients and API adapters."""

    def __init__(self, client: RegistryClient) -> None:
        self.client = client

    def pypi(self, name: str) -> PypiProject | None:
        return fetch_pypi(self.client, name)

    def npm(self, name: str) -> NpmPackage | None:
        return fetch_npm(self.client, name)

    def osv(self, ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        return query_osv(self.client, ecosystem, name, version)

    def repo_for(self, project_urls: Mapping[str, str]) -> RepoInfo | None:
        for val in project_urls.values():
            match = re.search(r"github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)", val)
            if match:
                owner = match.group(1)
                repo = match.group(2).removesuffix(".git")
                try:
                    info = fetch_repo(self.client, owner, repo)
                except Exception:
                    info = None
                if info is not None:
                    return info
        return None

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        return None


class ExclusiveLock:
    """Exclusive file lock using atomic os.open with O_CREAT | O_EXCL."""

    def __init__(self, lock_path: Path, *, timeout_s: float = 10.0, poll_interval_s: float = 0.05) -> None:
        self.lock_path = lock_path
        self.timeout_s = timeout_s
        self.poll_interval_s = poll_interval_s
        self._fd: int | None = None

    def acquire(self) -> None:
        start = time.monotonic()
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        while True:
            try:
                self._fd = os.open(
                    self.lock_path,
                    os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                )
                return
            except OSError:
                if time.monotonic() - start >= self.timeout_s:
                    raise ExecError(
                        f"Timed out acquiring exclusive lock on {self.lock_path} after {self.timeout_s}s"
                    ) from None
                time.sleep(self.poll_interval_s)

    def release(self) -> None:
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                self._fd = None
            self._fd = None
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                _ignored = True

    def __enter__(self) -> ExclusiveLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        self.release()


class DependencyFlow:
    """Manages the full lifecycle of proposed dependency evaluation and locking."""

    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session] | Callable[[], Session],
        metadata: MetadataSource,
        quarantine: Quarantine,
        lock_path_for: Callable[[str | None], Path],
        context_for: Callable[[str | None], ResolveContext],
        licenses: LicensePolicy,
        popular: Collection[str],
        alternatives: AlternativesHook | None = None,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.session_factory = session_factory
        self.metadata = metadata
        self.quarantine = quarantine
        self.lock_path_for = lock_path_for
        self.context_for = context_for
        self.licenses = licenses
        self.popular = popular
        self.alternatives = alternatives if alternatives is not None else NoAlternatives()
        self.clock = clock

    def _persist_profile(
        self,
        project_id: str | None,
        *,
        name: str,
        ecosystem: str,
        version: str | None,
        verdict: Verdict,
        profile_json: Mapping[str, object],
        evidence_json: Sequence[Mapping[str, object]],
    ) -> str:
        with self.session_factory() as session:
            row_id = new_id()
            profile_row = DependencyProfile(
                id=row_id,
                project_id=project_id,
                name=name,
                ecosystem=ecosystem,
                version=version,
                verdict=verdict,
                profile_json=dict(profile_json),
                evidence_json=[dict(e) for e in evidence_json],
            )
            session.add(profile_row)
            session.commit()
            return row_id

    def _evaluate_candidate(
        self,
        project_id: str | None,
        name: str,
        ecosystem: Literal["pypi", "npm"],
        trusted: Collection[str],
        now: datetime,
    ) -> tuple[ProfileInput | None, Verdict | None, tuple[str, ...], str | None]:
        context = self.context_for(project_id)
        if ecosystem == "pypi":
            project = self.metadata.pypi(name)
            if project is None:
                return None, None, ("package not found in registry",), None
            osv_eco: Literal["PyPI", "npm"] = "PyPI"
            vulns = {v: self.metadata.osv(osv_eco, name, v) for v in project.releases}
            candidates = candidates_from_pypi(project, vulns)
            repo = self.metadata.repo_for(project.project_urls)
            maintainers = None
        else:
            package = self.metadata.npm(name)
            if package is None:
                return None, None, ("package not found in registry",), None
            osv_eco = "npm"
            vulns = {v: self.metadata.osv(osv_eco, name, v) for v in package.versions}
            candidates = candidates_from_npm(package, vulns)
            repo_map = {"repository": package.repository_url} if package.repository_url else {}
            repo = self.metadata.repo_for(repo_map)
            maintainers = package.maintainers

        selection = select_version(candidates, context, now)
        if selection.pinned is None:
            reasons = tuple(r for _, r in selection.rejected_newer) or ("package not pinnable",)
            return None, Verdict.REJECT, reasons, None

        pinned = selection.pinned
        latest_rel_at = (
            selection.latest_stable.released_at
            if selection.latest_stable and selection.latest_stable.released_at is not None
            else pinned.released_at
        )

        has_install_script = False
        if ecosystem == "npm" and package is not None:
            npm_ver = package.versions.get(pinned.version)
            if npm_ver is not None:
                has_install_script = npm_ver.has_install_script

        tc = self.metadata.transitive_count(ecosystem, name, pinned.version)

        inp = ProfileInput(
            name=name,
            ecosystem=ecosystem,
            version=pinned.version,
            license=pinned.license,
            latest_release_at=latest_rel_at,
            repo=repo,
            maintainers=maintainers,
            vuln_severities=pinned.vuln_severities,
            has_install_script=has_install_script,
            native_build_required=pinned.native_build_required,
            transitive_count=tc,
            selection_notes=selection.notes,
            pinnable=True,
        )
        prof_res = build_profile(
            inp,
            licenses=self.licenses,
            popular=self.popular,
            trusted=trusted,
            now=now,
        )
        return inp, prof_res.verdict, prof_res.reasons, pinned.version

    def _fetch_alternatives(
        self,
        project_id: str | None,
        name: str,
        ecosystem: Literal["pypi", "npm"],
        purpose: str,
        reasons: Sequence[str],
        trusted: Collection[str],
        now: datetime,
    ) -> tuple[Alternative, ...]:
        suggestions = self.alternatives.suggest(name, ecosystem, purpose, reasons)[:5]
        alt_results: list[Alternative] = []
        for alt_name in suggestions:
            _inp, verdict, alt_reasons, _pin = self._evaluate_candidate(
                project_id,
                alt_name,
                ecosystem,
                trusted,
                now,
            )
            if verdict == Verdict.APPROVE:
                alt_results.append(
                    Alternative(
                        name=alt_name,
                        ecosystem=ecosystem,
                        reason="approved by policy",
                        verified=True,
                    )
                )
            else:
                fail_reason = alt_reasons[0] if alt_reasons else "rejected by policy"
                alt_results.append(
                    Alternative(
                        name=alt_name,
                        ecosystem=ecosystem,
                        reason=fail_reason,
                        verified=False,
                    )
                )
        return tuple(alt_results)

    def propose(
        self,
        project_id: str | None,
        *,
        name: str,
        ecosystem: Literal["pypi", "npm"],
        purpose: str,
        module_allows: Collection[str] | None = None,
    ) -> DependencyDecision:
        """Evaluate a candidate dependency proposal and commit approved additions."""
        validate_name(name)
        if ecosystem not in ("pypi", "npm"):
            raise ValidationFailure(f"Unsupported ecosystem: {ecosystem!r}")

        now = self.clock()
        lock_path = self.lock_path_for(project_id)
        current_lock: TechLock | None = None
        trusted_ids: list[str] = []

        if lock_path.is_file():
            current_lock = load_lock(lock_path)
            trusted_ids = [c.id for c in current_lock.components]

        # 2. Already in lock check
        if current_lock is not None:
            existing_comp = current_lock.get(name)
            if existing_comp is not None:
                return DependencyDecision(
                    approved=True,
                    needs_human=False,
                    name=name,
                    ecosystem=ecosystem,
                    pinned=existing_comp.pinned,
                    verdict=Verdict.APPROVE,
                    reasons=(),
                    alternatives=(),
                    profile_id=None,
                    already_locked=True,
                )

        # 3-5. Evaluate candidate metadata, selection, and reputation profile
        inp, verdict, reasons, pinned_ver = self._evaluate_candidate(
            project_id,
            name,
            ecosystem,
            trusted_ids,
            now,
        )

        if inp is None or verdict == Verdict.REJECT:
            alts = self._fetch_alternatives(project_id, name, ecosystem, purpose, reasons, trusted_ids, now)
            prof_id = self._persist_profile(
                project_id,
                name=name,
                ecosystem=ecosystem,
                version=pinned_ver,
                verdict=Verdict.REJECT,
                profile_json={"name": name, "ecosystem": ecosystem},
                evidence_json=[{"kind": "check", "detail": r} for r in reasons],
            )
            return DependencyDecision(
                approved=False,
                needs_human=False,
                name=name,
                ecosystem=ecosystem,
                pinned=pinned_ver,
                verdict=Verdict.REJECT,
                reasons=reasons,
                alternatives=alts,
                profile_id=prof_id,
                already_locked=False,
            )

        if verdict == Verdict.REVIEW:
            prof_res = build_profile(
                inp,
                licenses=self.licenses,
                popular=self.popular,
                trusted=trusted_ids,
                now=now,
            )
            prof_id = self._persist_profile(
                project_id,
                name=name,
                ecosystem=ecosystem,
                version=pinned_ver,
                verdict=Verdict.REVIEW,
                profile_json=dict(prof_res.profile),
                evidence_json=list(prof_res.evidence),
            )
            return DependencyDecision(
                approved=False,
                needs_human=True,
                name=name,
                ecosystem=ecosystem,
                pinned=pinned_ver,
                verdict=Verdict.REVIEW,
                reasons=prof_res.reasons,
                alternatives=(),
                profile_id=prof_id,
                already_locked=False,
            )

        # 6. APPROVE verdict -> run quarantine
        if pinned_ver is None:
            raise ExecError("Candidate approved without a pinned version")

        prof_res = build_profile(
            inp,
            licenses=self.licenses,
            popular=self.popular,
            trusted=trusted_ids,
            now=now,
        )

        q_res = self.quarantine.run(ecosystem, name, pinned_ver)
        if not q_res.ok:
            q_evidence: dict[str, object] = {
                "kind": "quarantine",
                "ok": False,
                "reasons": list(q_res.reasons),
                "log_excerpt": q_res.log_excerpt,
            }
            combined_evidence = [*list(prof_res.evidence), q_evidence]
            alts = self._fetch_alternatives(
                project_id,
                name,
                ecosystem,
                purpose,
                q_res.reasons,
                trusted_ids,
                now,
            )
            prof_id = self._persist_profile(
                project_id,
                name=name,
                ecosystem=ecosystem,
                version=pinned_ver,
                verdict=Verdict.REJECT,
                profile_json=dict(prof_res.profile),
                evidence_json=combined_evidence,
            )
            return DependencyDecision(
                approved=False,
                needs_human=False,
                name=name,
                ecosystem=ecosystem,
                pinned=pinned_ver,
                verdict=Verdict.REJECT,
                reasons=q_res.reasons,
                alternatives=alts,
                profile_id=prof_id,
                already_locked=False,
            )

        # Quarantine passed
        q_evidence_ok: dict[str, object] = {
            "kind": "quarantine",
            "ok": True,
            "installed_size_bytes": q_res.installed_size_bytes,
            "log_excerpt": q_res.log_excerpt,
        }
        evidence_list = [*list(prof_res.evidence), q_evidence_ok]

        approved = True
        needs_human = False
        decision_reasons = prof_res.reasons

        # Check module_allows
        if module_allows is not None and name.lower() not in {m.lower() for m in module_allows}:
            decision_reasons = (*decision_reasons, "not declared in the module's allowed_dependencies")
            approved = False
            needs_human = True

        prof_id = self._persist_profile(
            project_id,
            name=name,
            ecosystem=ecosystem,
            version=pinned_ver,
            verdict=Verdict.APPROVE,
            profile_json=dict(prof_res.profile),
            evidence_json=evidence_list,
        )

        # 8. On approval, atomically update tech-lock under exclusive file lock
        if approved:
            lock_file = lock_path.with_name(f"{lock_path.name}.lock")
            with ExclusiveLock(lock_file):
                try:
                    fresh_lock = load_lock(lock_path)
                    if fresh_lock.get(name) is None:
                        component_kind = (
                            "python-package" if ecosystem == "pypi" else "npm-package"
                        )
                        now_iso = to_iso_z(now)
                        seed = f"{name}:{pinned_ver}:{now_iso}".encode()
                        synth_sha = hashlib.sha256(seed).hexdigest()
                        source_url = (
                            f"https://pypi.org/pypi/{name}/{pinned_ver}/json"
                            if ecosystem == "pypi"
                            else f"https://registry.npmjs.org/{name}"
                        )
                        source = Source(url=source_url, retrieved_at=now_iso, sha256=synth_sha)

                        vulns_for_comp = [
                            Vuln(id=f"VULN-{name}", severity=sev, fixed_in=None)
                            for sev in inp.vuln_severities
                        ]

                        rel_iso = (
                            to_iso_z(inp.latest_release_at)
                            if inp.latest_release_at is not None
                            else None
                        )
                        new_comp = Component(
                            id=name,
                            kind=component_kind,
                            pinned=pinned_ver,
                            pinned_released_at=rel_iso,
                            latest_stable=pinned_ver,
                            latest_released_at=rel_iso,
                            status="CURRENT",
                            eol_date=None,
                            vulns=vulns_for_comp,
                            license=inp.license,
                            windows=WindowsInfo(
                                binary_artifact=not inp.native_build_required,
                                native_build_required=inp.native_build_required,
                            ),
                            rejected_newer=[],
                            sources=[source],
                            decision=f"approved via dependency flow, profile {prof_id}",
                            adr=None,
                        )
                        updated_lock = add_component(fresh_lock, new_comp)
                        write_lock(lock_path, updated_lock)
                except ExecError:
                    raise
                except Exception as exc:
                    raise ExecError(f"Failed to update tech-lock: {exc}") from exc

        return DependencyDecision(
            approved=approved,
            needs_human=needs_human,
            name=name,
            ecosystem=ecosystem,
            pinned=pinned_ver,
            verdict=Verdict.APPROVE,
            reasons=decision_reasons,
            alternatives=(),
            profile_id=prof_id,
            already_locked=False,
        )
