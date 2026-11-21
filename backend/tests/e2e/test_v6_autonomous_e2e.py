"""V6 Prompt 06C: End-to-End proof of Unified Profile, Deep Analysis & Closed-Loop Task Execution."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from app.bootstrap import RuntimeOverrides, create_production_app
from app.core.config import Settings, ensure_data_dirs
from app.llm.types import CompletionRequest, CompletionResponse, ModelInfo, Usage
from app.memory.brain_hygiene import LESSONS_FILE


class _DeterministicV6Provider:
    """In-process deterministic CLI provider simulating fail-on-1 -> fix-on-2 edits."""

    name = "antigravity_cli"
    keyless = True
    local = False
    cli_provider = True

    def __init__(self) -> None:
        self.agent_calls = 0

    def is_available(self) -> bool:
        return True

    async def list_models(self) -> list[ModelInfo]:
        return [
            ModelInfo(
                provider="antigravity_cli",
                id="gemini-4-neon-high",
                context_window=1_000_000,
                input_price_per_mtok=0.0,
                output_price_per_mtok=0.0,
            ),
            ModelInfo(
                provider="antigravity_cli",
                id="gemini-3.8-flash-low",
                context_window=1_000_000,
                input_price_per_mtok=0.0,
                output_price_per_mtok=0.0,
            ),
            ModelInfo(
                provider="antigravity_cli",
                id="claude-sonnet-5-5-high",
                context_window=200_000,
                input_price_per_mtok=0.0,
                output_price_per_mtok=0.0,
            ),
        ]

    async def complete(self, request: CompletionRequest) -> CompletionResponse:
        # Handle structured JSON Brain synthesis requests cleanly
        if request.json_schema is not None:
            text = (
                '{"core_invariants_md": "# Core Invariants\\n\\n- Strict typing and tested math.", '
                '"architecture_concept_md": "# Architecture\\n\\n- Single calc.py service module.", '
                '"conventions_md": "# Conventions\\n\\n- Keep functions pure.", '
                '"extracted_rules": ["Always run pytest on calc.py changes."]}'
            )
            return CompletionResponse(
                text=text,
                provider=self.name,
                model=request.model,
                usage=Usage(tokens_in=200, tokens_out=80, tokens_cache_read=0, tokens_cache_write=0),
            )

        # Agent task execution: fail with syntax error on attempt 1, auto-fix on attempt 2
        if request.cwd is not None and request.execution_mode == "accept-edits":
            self.agent_calls += 1
            target = request.cwd / "calc.py"
            if self.agent_calls == 1:
                target.write_text("def add(a: int, b: int) -> int:\n    return a +\n", encoding="utf-8")
                reply = "Drafted calc.py (attempt 1)"
            else:
                target.write_text(
                    "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                    "def sub(a: int, b: int) -> int:\n    return a - b\n",
                    encoding="utf-8",
                )
                reply = "Fixed syntax error and implemented sub(a, b)"
            return CompletionResponse(
                text=reply,
                provider=self.name,
                model=request.model,
                usage=Usage(tokens_in=350, tokens_out=90, tokens_cache_read=200, tokens_cache_write=50),
            )

        return CompletionResponse(
            text="Acknowledged.",
            provider=self.name,
            model=request.model,
            usage=Usage(tokens_in=50, tokens_out=10),
        )


def _init_sample_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "e2e@gladron.local"],
        cwd=repo,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "config", "user.name", "Gladron E2E"], cwd=repo, check=True, capture_output=True)
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)


def test_v6_full_zero_config_brownfield_and_closed_loop_e2e(tmp_path: Path) -> None:
    repo = tmp_path / "sample_repo"
    _init_sample_repo(repo)
    data_root = tmp_path / "gladron_data"
    dirs = ensure_data_dirs(data_root)

    token = "v6-e2e-deterministic-token-1234567890abcdef"
    settings = Settings(
        allowed_project_roots=[str(tmp_path)],
        execution_mode="cli",
    )
    provider = _DeterministicV6Provider()
    runtime, app = create_production_app(
        settings=settings,
        dirs=dirs,
        overrides=RuntimeOverrides(
            token=token,
            provider_clients={"antigravity_cli": provider},
        ),
    )

    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app, base_url=f"http://127.0.0.1:{settings.api_port}") as client:
        # 1. Create project pointing to existing repo
        create_res = client.post(
            "/api/projects",
            headers=headers,
            json={"name": "Sample E2E", "repo_path": str(repo)},
        )
        assert create_res.status_code in (200, 201), create_res.text
        pid = create_res.json()["id"]

        # 2. Unified 2-choice profile selection (CLI Tool + Primary Model)
        prof_res = client.put(
            f"/api/projects/{pid}/profile",
            headers=headers,
            json={
                "tool_id": "antigravity",
                "provider": "antigravity_cli",
                "model": "gemini-4-neon-high",
                "execution_mode": "cli",
            },
        )
        assert prof_res.status_code == 200, prof_res.text
        prof = prof_res.json()
        assert prof["active_tool_id"] == "antigravity"
        assert prof["primary_model"] == "gemini-4-neon-high"
        assert prof["ready"] is True

        # 3. Create a chat session and execute a closed-loop Agent task
        chat_res = client.post(f"/api/projects/{pid}/chats", headers=headers, json={"title": "V6 Task"})
        assert chat_res.status_code in (200, 201), chat_res.text
        chat_id = chat_res.json()["id"]

        msg_res = client.post(
            f"/api/projects/{pid}/chats/{chat_id}/messages",
            headers=headers,
            json={"content": "Add sub(a, b) to calc.py", "mode": "agent"},
        )
        assert msg_res.status_code == 200, msg_res.text
        body: dict[str, Any] = msg_res.json()
        verif = body.get("verification")
        assert verif is not None
        assert verif["status"] == "verified_passed"
        assert verif["attempts"] == 2
        assert "calc.py" in verif["files_changed"]
        assert verif["brain_updated"] is True

        # 4. Verify Brain learned from Attempt 1 failure -> Attempt 2 fix
        brain_path = dirs.projects / pid / "brain" / LESSONS_FILE
        assert brain_path.is_file()
        assert "calc.py" in brain_path.read_text(encoding="utf-8")

        # 5. Verify Auto-Build status endpoint responds cleanly
        ab_res = client.get(f"/api/projects/{pid}/autobuild/status", headers=headers)
        assert ab_res.status_code == 200
        assert ab_res.json()["phase"] == "idle"
    _ = runtime
