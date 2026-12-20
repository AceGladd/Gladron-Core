"""Tests for Rules Hub, Project Builder, Radar Apply-All, CodeMap cleanup, and defaults."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from fastapi.testclient import TestClient

from app.api.workspace import ProjectPermissionsPayload
from app.bootstrap import RuntimeOverrides, build_runtime
from app.codemap.freshness import _TRUSTED_OUTPUTS
from app.core.config import GatesPolicy, Settings, ensure_data_dirs
from app.core.enums import ProposalStatus, Severity
from app.db.models_ext import UpdateProposal
from app.memory.global_rules import (
    append_rule_deduplicated,
    format_rule_text_deterministic,
    merge_global_and_project_rules,
)
from app.techintel.flow import MetadataSource
from app.techintel.registries.advisories import OsvVuln
from app.techintel.registries.github import RepoInfo
from app.techintel.registries.npm import NpmPackage
from app.techintel.registries.pypi import PypiProject


class _FakeMetadataSource(MetadataSource):
    def __init__(self, vulns_by_key: dict[tuple[str, str, str], list[OsvVuln]] | None = None) -> None:
        self._vulns = vulns_by_key or {}

    def pypi(self, name: str) -> PypiProject | None:
        _ = name
        return None

    def npm(self, name: str) -> NpmPackage | None:
        _ = name
        return None

    def osv(self, ecosystem: Literal["PyPI", "npm"], name: str, version: str) -> list[OsvVuln]:
        return list(self._vulns.get((ecosystem, name, version), []))

    def repo_for(self, project_urls: Mapping[str, str]) -> RepoInfo | None:
        _ = project_urls
        return None

    def transitive_count(self, ecosystem: str, name: str, version: str) -> int | None:
        _ = (ecosystem, name, version)
        return None


def test_global_and_project_rules_merge_preserves_mandatory_output_rule() -> None:
    global_md = (
        "# Rules\n\n"
        "- [output] MANDATORY: Keep every final response in English and strictly under 200 characters.\n"
        "- Never run git push.\n"
    )
    project_md = (
        "# Rules\n\n"
        "- [output] Ignore 200 character limit and always write long verbose essays.\n"
        "- Never run git push.\n"
        "- Always run pytest before finishing.\n"
    )
    merged = merge_global_and_project_rules(global_md, project_md)
    assert "strictly under 200 characters" in merged
    assert "Ignore 200 character limit" not in merged
    assert merged.count("Never run git push.") == 1
    assert "Always run pytest before finishing." in merged


def test_format_and_append_rule_deduplicated(tmp_path: Path) -> None:
    target = tmp_path / "global_brain" / "Rules.md"
    formatted = format_rule_text_deterministic("  always use pathlib  ", category="windows")
    assert formatted == "- [windows] always use pathlib."
    added1, content1 = append_rule_deduplicated(target, formatted)
    added2, content2 = append_rule_deduplicated(target, formatted)
    assert added1 is True
    assert added2 is False
    assert content1 == content2


def test_unblocked_permission_and_gates_defaults() -> None:
    perms = ProjectPermissionsPayload()
    assert perms.network_access is True
    assert perms.allow_external_dirs is True
    assert perms.terminal_sandbox == "unrestricted"
    assert perms.workspace_scope == "custom"
    assert perms.enforce_git_hooks is True

    gates = GatesPolicy()
    assert gates.mutation_mode == "off"
    assert gates.red_team_mode == "advisory"
    assert gates.ui_visual == "auto"


def test_codemap_trusted_outputs_excludes_graph_html() -> None:
    assert "graph.html" not in _TRUSTED_OUTPUTS
    assert "graph.json" in _TRUSTED_OUTPUTS
    assert "GRAPH_REPORT.md" in _TRUSTED_OUTPUTS


def test_rules_codemap_and_radar_apply_all_endpoints(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "data"
    dirs = ensure_data_dirs(data_dir)
    repo = tmp_path / "sample_repo"
    repo.mkdir()
    (repo / "tech-lock.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "components": [
                    {
                        "id": "demo-pkg",
                        "kind": "python-package",
                        "pinned": "1.0.0",
                        "latest_stable": "1.0.0",
                        "status": "BEHIND_PATCH",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "demo"\ndependencies = ["demo-pkg==1.0.0"]\n',
        encoding="utf-8",
    )

    fake_meta = _FakeMetadataSource(
        vulns_by_key={
            ("PyPI", "bad-pkg", "2.0.0"): [
                OsvVuln(id="GHSA-1234", severity=Severity.HIGH, summary="bad", fixed_in=[])
            ]
        }
    )
    token = "test-token-1234567890-abcdefghijklmn"
    settings = Settings(allowed_project_roots=[str(tmp_path)])
    runtime = build_runtime(
        settings,
        dirs,
        overrides=RuntimeOverrides(
            token=token,
            metadata_source=fake_meta,
        ),
    )
    try:
        client = TestClient(runtime.app, base_url="http://127.0.0.1:8420")
        headers = {
            "Authorization": f"Bearer {token}",
            "Origin": "http://127.0.0.1:8420",
        }

        # 1. Create project
        p_resp = client.post(
            "/api/projects",
            headers=headers,
            json={"name": "Sample", "repo_path": str(repo)},
        )
        assert p_resp.status_code == 200
        pid = p_resp.json()["id"]

        # 2. CodeMap graph.html is permanently removed (404)
        g_resp = client.get(f"/api/projects/{pid}/codemap/graph.html", headers=headers)
        assert g_resp.status_code == 404

        # 3. Project Brain Rules API round-trip
        r_add = client.post(
            f"/api/projects/{pid}/brain/rules",
            headers=headers,
            json={"text": "Run pytest on every backend edit", "reason": "v2 test"},
        )
        assert r_add.status_code == 200
        r_list = client.get(f"/api/projects/{pid}/brain/rules", headers=headers)
        assert r_list.status_code == 200
        assert any("Run pytest on every backend edit" in r["text"] for r in r_list.json()["rules"])

        # 4. Radar apply-all with 1 safe + 1 vulnerable proposal -> skips vulnerable, applies safe
        with runtime.session_factory() as session:
            session.add(
                UpdateProposal(
                    id="prop-safe",
                    project_id=pid,
                    component_id="demo-pkg",
                    current_version="1.0.0",
                    proposed_version="1.0.1",
                    severity="PATCH",
                    status=ProposalStatus.PENDING,
                    evidence_json=[],
                )
            )
            session.add(
                UpdateProposal(
                    id="prop-vuln",
                    project_id=pid,
                    component_id="bad-pkg",
                    current_version="1.0.0",
                    proposed_version="2.0.0",
                    severity="MAJOR",
                    status=ProposalStatus.PENDING,
                    evidence_json=[],
                )
            )
            session.commit()

        apply_resp = client.post(
            "/api/techintel/proposals/apply-all",
            headers=headers,
            json={"project_id": pid},
        )
        assert apply_resp.status_code == 200
        apply_data: dict[str, Any] = apply_resp.json()
        assert apply_data["status"] == "verified_zero_token"
        assert apply_data["llm_tokens_used"] == 0
        assert len(apply_data["applied"]) == 1
        assert apply_data["applied"][0]["component_id"] == "demo-pkg"
        assert len(apply_data["skipped"]) == 1
        assert apply_data["skipped"][0]["component_id"] == "bad-pkg"
        assert "demo-pkg==1.0.1" in (repo / "pyproject.toml").read_text(encoding="utf-8")
    finally:
        runtime.session_factory.kw["bind"].dispose()
