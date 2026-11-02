"""Outer loop CI workflow generator, validator, and status fetcher.

Generates hardened, deterministic GitHub Actions workflow files (.github/workflows/gladron-ci.yml)
where every action is SHA-pinned and all tool versions originate strictly from caller specifications.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Literal
from uuid import uuid4

from app.core.errors import ValidationFailure
from app.core.paths import resolve_within
from app.techintel.registries.base import Fetched, RegistryClient, RegistryError
from app.techintel.tech_lock import TechLock

REQUIRED_ACTIONS: Final[tuple[str, ...]] = (
    "actions/checkout",
    "actions/setup-python",
    "actions/setup-node",
    "actions/upload-artifact",
    "actions/dependency-review-action",
)

OPTIONAL_ACTIONS: Final[tuple[str, ...]] = (
    "github/codeql-action",
)

SHA_RE: Final[re.Pattern[str]] = re.compile(r"sha=([0-9a-f]{40})")
HEX_SHA_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-f]{40}$")


def pinned_actions(lock: TechLock) -> dict[str, tuple[str, str]]:
    """Extract pinned GitHub Actions from a TechLock.

    For every component of kind 'github-action', extracts the 40-hex commit SHA
    from the decision field (via `sha=([0-9a-f]{40})`) and the tag from `pinned`.
    Components without a valid SHA or unpinned are omitted.
    """
    result: dict[str, tuple[str, str]] = {}
    for comp in lock.components:
        if comp.kind != "github-action":
            continue
        if not comp.pinned:
            continue
        m = SHA_RE.search(comp.decision)
        if not m:
            continue
        sha = m.group(1)
        result[comp.id] = (sha, comp.pinned)
    return result


@dataclass(frozen=True, slots=True)
class WorkflowSpec:
    """Specification used to render the outer-loop CI workflow."""

    has_python: bool
    has_node: bool
    python_version: str
    node_version: str
    run_codeql: bool
    test_command: str | None
    project_name: str
    semgrep_version: str | None = None
    cyclonedx_version: str | None = None


def _action_uses(
    action_key: str,
    actions: Mapping[str, tuple[str, str]],
    *,
    subpath: str = "",
) -> str:
    """Format a uses: line with 40-hex commit SHA and tag comment."""
    entry = actions.get(action_key)
    if entry is None:
        raise ValidationFailure(f"action {action_key} is not pinned in the tech lock")
    sha, tag = entry
    if not isinstance(sha, str) or not HEX_SHA_RE.fullmatch(sha):
        raise ValidationFailure(f"action {action_key} is not pinned in the tech lock")
    target = f"{action_key}{subpath}" if subpath else action_key
    return f"{target}@{sha} # {tag}"


def render_workflow(spec: WorkflowSpec, actions: Mapping[str, tuple[str, str]]) -> str:
    """Render a hardened, deterministic gladron-ci.yml workflow.

    Every action is SHA-pinned to a 40-character commit hash. Tool versions are
    derived exclusively from the provided WorkflowSpec and action pins.
    """
    # 1. Validate required actions for the specified toolchain
    checkout_uses = _action_uses("actions/checkout", actions)
    dep_review_uses = _action_uses("actions/dependency-review-action", actions)
    upload_artifact_uses = _action_uses("actions/upload-artifact", actions)

    setup_python_uses = ""
    if spec.has_python:
        setup_python_uses = _action_uses("actions/setup-python", actions)

    setup_node_uses = ""
    if spec.has_node:
        setup_node_uses = _action_uses("actions/setup-node", actions)

    # 2. Build header and top-level triggers/permissions
    lines: list[str] = [
        "name: gladron-ci",
        "",
        "on:",
        "  push:",
        "    branches:",
        "      - main",
        "  pull_request: {}",
        "",
        "permissions:",
        "  contents: read",
        "",
        "concurrency:",
        "  group: ${{ github.workflow }}-${{ github.ref }}",
        "  cancel-in-progress: true",
        "",
        "jobs:",
    ]

    # 3. Test job
    lines.extend([
        "  test:",
        "    name: test",
        "    runs-on: ubuntu-latest",
        "    steps:",
        "      - name: Checkout repository",
        f"        uses: {checkout_uses}",
    ])

    if spec.has_python:
        lines.extend([
            "      - name: Set up Python",
            f"        uses: {setup_python_uses}",
            "        with:",
            f'          python-version: "{spec.python_version}"',
        ])

    if spec.has_node:
        lines.extend([
            "      - name: Set up Node.js",
            f"        uses: {setup_node_uses}",
            "        with:",
            f'          node-version: "{spec.node_version}"',
        ])

    if spec.has_python:
        lines.extend([
            "      - name: Install Python dependencies",
            "        run: |",
            "          if [ -f requirements.lock ]; then",
            "            pip install --require-hashes -r requirements.lock",
            "          elif [ -f requirements.txt ]; then",
            "            pip install -r requirements.txt",
            "          fi",
        ])

    if spec.has_node:
        lines.extend([
            "      - name: Install Node dependencies",
            "        run: npm ci --ignore-scripts",
        ])

    # Test run step
    if spec.test_command is not None:
        cmd_stripped = spec.test_command.strip()
        if "\n" in cmd_stripped:
            lines.extend([
                "      - name: Run tests",
                "        run: |",
            ])
            lines.extend(f"          {sub_line}" for sub_line in cmd_stripped.splitlines())
        else:
            lines.extend([
                "      - name: Run tests",
                f"        run: {cmd_stripped}",
            ])
    else:
        if spec.has_python and spec.has_node:
            lines.extend([
                "      - name: Run tests",
                "        run: |",
                "          pytest",
                "          npm test",
            ])
        elif spec.has_python:
            lines.extend([
                "      - name: Run tests",
                "        run: pytest",
            ])
        elif spec.has_node:
            lines.extend([
                "      - name: Run tests",
                "        run: npm test",
            ])
        else:
            lines.extend([
                "      - name: Run tests",
                "        run: pytest",
            ])

    lines.append("")

    # 4. Security job
    lines.extend([
        "  security:",
        "    name: security",
        "    runs-on: ubuntu-latest",
        "    steps:",
        "      - name: Checkout repository",
        f"        uses: {checkout_uses}",
    ])

    if spec.semgrep_version is not None:
        lines.extend([
            "      - name: Run Semgrep",
            "        run: |",
            f"          pip install semgrep=={spec.semgrep_version}",
            "          semgrep scan --config auto --error",
        ])
    else:
        lines.append("      # Semgrep step omitted: semgrep_version not set")

    if "gitleaks/gitleaks-action" in actions:
        gitleaks_uses = _action_uses("gitleaks/gitleaks-action", actions)
        lines.extend([
            "      - name: Run Gitleaks",
            f"        uses: {gitleaks_uses}",
        ])
    else:
        lines.append(
            "      # Gitleaks step omitted: gitleaks/gitleaks-action is not pinned in tech-lock"
        )

    if "google/osv-scanner-action" in actions:
        osv_uses = _action_uses("google/osv-scanner-action", actions)
        lines.extend([
            "      - name: Run OSV Scanner",
            f"        uses: {osv_uses}",
        ])
    else:
        if spec.has_python and spec.has_node:
            lines.extend([
                "      - name: Run audit fallback",
                "        run: |",
                "          pip-audit",
                "          npm audit",
            ])
        elif spec.has_python:
            lines.extend([
                "      - name: Run audit fallback",
                "        run: pip-audit",
            ])
        elif spec.has_node:
            lines.extend([
                "      - name: Run audit fallback",
                "        run: npm audit",
            ])
        else:
            lines.extend([
                "      - name: Run audit fallback",
                "        run: pip-audit",
            ])

    lines.append("")

    # 5. Dependency Review job
    lines.extend([
        "  dependency-review:",
        "    name: dependency-review",
        "    runs-on: ubuntu-latest",
        "    if: github.event_name == 'pull_request'",
        "    permissions:",
        "      contents: read",
        "      pull-requests: write",
        "    steps:",
        "      - name: Checkout repository",
        f"        uses: {checkout_uses}",
        "      - name: Dependency Review",
        f"        uses: {dep_review_uses}",
        "",
    ])

    # 6. SBOM job
    lines.extend([
        "  sbom:",
        "    name: sbom",
        "    runs-on: ubuntu-latest",
        "    steps:",
        "      - name: Checkout repository",
        f"        uses: {checkout_uses}",
    ])

    if spec.cyclonedx_version is not None:
        lines.extend([
            "      - name: Generate CycloneDX SBOM",
            "        run: |",
            f"          pip install cyclonedx-bom=={spec.cyclonedx_version}",
            "          cyclonedx-py requirements -o sbom.json",
        ])
    else:
        lines.append("      # CycloneDX SBOM generation omitted: cyclonedx_version not set")

    lines.extend([
        "      - name: Upload SBOM artifact",
        f"        uses: {upload_artifact_uses}",
        "        with:",
        "          name: sbom",
        "          path: sbom.json",
    ])

    # 7. Optional CodeQL job
    if spec.run_codeql and "github/codeql-action" in actions:
        codeql_init = _action_uses("github/codeql-action", actions, subpath="/init")
        codeql_analyze = _action_uses("github/codeql-action", actions, subpath="/analyze")
        if spec.has_python and spec.has_node:
            languages = "python, javascript-typescript"
        elif spec.has_node:
            languages = "javascript-typescript"
        else:
            languages = "python"

        lines.extend([
            "",
            "  codeql:",
            "    name: codeql",
            "    runs-on: ubuntu-latest",
            "    permissions:",
            "      contents: read",
            "      security-events: write",
            "    steps:",
            "      - name: Checkout repository",
            f"        uses: {checkout_uses}",
            "      - name: Initialize CodeQL",
            f"        uses: {codeql_init}",
            "        with:",
            f"          languages: {languages}",
            "      - name: Perform CodeQL Analysis",
            f"        uses: {codeql_analyze}",
        ])

    return "\n".join(lines) + "\n"


def validate_workflow_text(text: str) -> list[str]:
    """Validate GitHub Actions workflow YAML text against security and formatting constraints."""
    problems: list[str] = []

    # 1. Tabs forbidden
    if "\t" in text:
        problems.append("Tabs are not allowed in workflow YAML; use spaces.")

    # 2. CRLF line endings forbidden
    if "\r" in text:
        problems.append("CRLF line endings are forbidden; use LF.")

    # 3. Missing top-level permissions block
    if not re.search(r"^permissions:\s*", text, re.MULTILINE):
        problems.append("Missing top-level permissions block.")

    # 4. Forbidden write-all permissions
    if re.search(r"\bpermissions:\s*write-all\b", text):
        problems.append("Forbidden permissions: write-all is not permitted.")

    # 5. Forbidden pull_request_target trigger
    if "pull_request_target" in text:
        problems.append("Forbidden trigger pull_request_target is not permitted.")

    # 6. Forbidden secrets reference
    if re.search(r"\$\{\{\s*secrets\.", text):
        problems.append("Forbidden ${{ secrets. reference found.")

    # 7. Forbidden curl | sh / wget | sh patterns
    if re.search(r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?(?:ba)?sh\b", text):
        problems.append("Forbidden curl/wget piped to sh/bash detected.")

    # 8. Check every uses: line has a 40-hex SHA
    for line_idx, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if re.search(r"\buses:\s*", stripped) and not re.search(
            r"\buses:\s*[^@\s]+@[0-9a-fA-F]{40}\b", stripped
        ):
            problems.append(
                f"Line {line_idx}: uses step without 40-hex SHA: '{stripped}'"
            )

    return problems


def write_workflow(repo: Path, text: str) -> Path:
    """Validate and atomically write gladron-ci.yml to .github/workflows/ inside repo."""
    problems = validate_workflow_text(text)
    if problems:
        raise ValidationFailure(f"Invalid workflow YAML: {'; '.join(problems)}")

    rel_dest = Path(".github") / "workflows" / "gladron-ci.yml"
    target_path = resolve_within(repo / rel_dest, [repo])
    target_path.parent.mkdir(parents=True, exist_ok=True)

    tmp_path = target_path.parent / f".tmp_{uuid4().hex}.yml"
    try:
        with tmp_path.open("w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        tmp_path.replace(target_path)
    except Exception:
        if tmp_path.exists():
            with contextlib.suppress(OSError):
                tmp_path.unlink()
        raise
    return target_path


async def fetch_ci_status(
    *,
    owner: str,
    repo: str,
    sha: str,
    client: RegistryClient,
) -> Literal["success", "failure", "pending", "unknown"]:
    """Query GitHub check-runs endpoint for a commit SHA and evaluate overall CI status.

    Returns:
      - 'success': all check runs completed successfully.
      - 'failure': any check run failed, was cancelled, or timed out.
      - 'pending': any check run is queued or in progress.
      - 'unknown': no check runs found, 404 response, or unrecognized data.
    """
    url = f"https://api.github.com/repos/{owner}/{repo}/commits/{sha}/check-runs"
    try:
        fetched: Fetched = await asyncio.to_thread(client.get_json, url, use_cache=False)
    except RegistryError as exc:
        status_code = exc.details.get("status_code")
        if status_code == 404 or "404" in str(exc):
            return "unknown"
        raise
    except Exception:
        return "unknown"

    if fetched.status_code == 404 or fetched.data is None:
        return "unknown"

    if not isinstance(fetched.data, dict):
        return "unknown"

    raw_runs = fetched.data.get("check_runs")
    if not isinstance(raw_runs, list) or len(raw_runs) == 0:
        return "unknown"

    runs = [r for r in raw_runs if isinstance(r, dict)]
    if not runs:
        return "unknown"

    # 1. Any failure/cancelled/timed_out -> failure
    for r in runs:
        conclusion = r.get("conclusion")
        if conclusion in ("failure", "cancelled", "timed_out", "action_required"):
            return "failure"

    # 2. Any queued/in_progress -> pending
    for r in runs:
        status = r.get("status")
        if status in ("queued", "in_progress"):
            return "pending"

    # 3. All runs success -> success
    all_success = all(r.get("conclusion") == "success" for r in runs)
    if all_success:
        return "success"

    return "unknown"
