"""Tests for V6 Prompt 05A: Unified Single-Source Model & CLI Profile Sync."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.api.llm import build_llm_router
from app.core.auth import TokenAuth
from app.core.config import Settings
from app.db.base import Base
from app.db.models_core import Project
from app.llm.model_sync import apply_unified_selection, resolve_unified_profile
from app.llm.registry import ModelRegistry
from app.llm.types import ModelInfo


def _sample_catalog() -> list[ModelInfo]:
    return [
        ModelInfo(
            provider="codex_cli",
            id="gpt-6.3-astra",
            context_window=1_050_000,
            input_price_per_mtok=0.0,
            output_price_per_mtok=0.0,
        ),
        ModelInfo(
            provider="codex_cli",
            id="gpt-6-luna",
            context_window=1_050_000,
            input_price_per_mtok=0.0,
            output_price_per_mtok=0.0,
        ),
        ModelInfo(
            provider="claude_cli",
            id="claude-sonnet-5-5",
            context_window=1_000_000,
            input_price_per_mtok=0.0,
            output_price_per_mtok=0.0,
        ),
    ]


def test_apply_unified_selection_derives_2_tier_and_cross_family_routes() -> None:
    catalog = _sample_catalog()
    updated = apply_unified_selection(
        {},
        tool_id="codex",
        provider_id="codex_cli",
        primary_model_id="gpt-6.3-astra",
        catalog_models=catalog,
    )

    assert updated["cli_worker"]["active_tool_id"] == "codex"
    assert updated["cli_worker"]["active_model_id"] == "gpt-6.3-astra"
    assert updated["model_preference"]["provider"] == "codex_cli"
    assert updated["model_preference"]["model"] == "gpt-6.3-astra"

    routes = updated["llm"]["routes"]
    # Strong coding & planning purposes use the user's primary model with NO silent fallback
    for purpose in ("default", "chat", "decompose", "inception", "diagnose"):
        assert routes[purpose]["provider"] == "codex_cli"
        assert routes[purpose]["model"] == "gpt-6.3-astra"
        assert "fallback_model" not in routes[purpose]
        assert "fallback_provider" not in routes[purpose]

    # Independent audit & red_team automatically use cross-family model (Claude vs OpenAI)
    for purpose in ("audit", "red_team"):
        assert routes[purpose]["provider"] == "claude_cli"
        assert routes[purpose]["model"] == "claude-sonnet-5-5"
        assert "fallback_model" not in routes[purpose]


def test_apply_unified_selection_preserves_explicit_custom_overrides_when_requested() -> None:
    catalog = _sample_catalog()
    initial = {
        "llm": {
            "routes": {
                "summarize": {
                    "provider": "claude_cli",
                    "model": "claude-sonnet-5-5",
                    "custom": True,
                }
            }
        }
    }
    updated = apply_unified_selection(
        initial,
        tool_id="codex",
        provider_id="codex_cli",
        primary_model_id="gpt-6.3-astra",
        catalog_models=catalog,
        preserve_custom_overrides=True,
    )
    assert updated["llm"]["routes"]["summarize"]["model"] == "claude-sonnet-5-5"
    assert updated["llm"]["routes"]["chat"]["model"] == "gpt-6.3-astra"


def test_profile_rest_endpoints_get_and_put_sync_atomically(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{tmp_path / 'profile_api.db'}")
    Base.metadata.create_all(engine)
    sf: sessionmaker[Session] = sessionmaker(bind=engine, expire_on_commit=False)

    pid = "f" * 32
    with sf() as s:
        s.add(Project(id=pid, name="sync-proj", target_repo_path=str(tmp_path)))
        s.commit()

    catalog = _sample_catalog()
    registry: Any = MagicMock(spec=ModelRegistry)
    registry.list.return_value = catalog
    cli_provider: Any = MagicMock()
    cli_provider.is_available.return_value = True
    cli_provider.keyless = True
    cli_provider.local = False

    token = "test-token-for-profile-sync-1234567890"
    auth = TokenAuth(token)
    app = FastAPI()
    app.include_router(
        build_llm_router(
            token_auth=auth,
            registry=registry,
            router=MagicMock(),
            providers={"codex_cli": cli_provider, "claude_cli": cli_provider},
            session_factory=sf,
            vault=None,
            settings_store=lambda: Settings(),
        )
    )
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {token}"}

    put_res = client.put(
        f"/api/projects/{pid}/profile",
        headers=headers,
        json={
            "tool_id": "codex",
            "provider": "codex_cli",
            "model": "gpt-6.3-astra",
            "execution_mode": "cli",
        },
    )
    assert put_res.status_code == 200
    body = put_res.json()
    assert body["active_tool_id"] == "codex"
    assert body["primary_model"] == "gpt-6.3-astra"
    assert body["reviewer_model"] == "claude-sonnet-5-5"
    assert body["ready"] is True

    get_res = client.get(f"/api/projects/{pid}/profile", headers=headers)
    assert get_res.status_code == 200
    assert get_res.json()["primary_model"] == "gpt-6.3-astra"

    # Also verify resolve_unified_profile directly
    with sf() as s:
        proj = s.get(Project, pid)
        assert proj is not None
        prof = resolve_unified_profile(
            proj.settings_json or {},
            global_mode="cli",
            vault=None,
            providers={"codex_cli": cli_provider, "claude_cli": cli_provider},
            catalog_models=catalog,
        )
        assert prof.reviewer_model == "claude-sonnet-5-5"
