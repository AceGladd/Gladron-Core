"""Unit tests for Google API Free-Tier integrations."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.bootstrap import RuntimeOverrides, build_runtime
from app.core.config import Settings, ensure_data_dirs
from app.llm.google_pro import (
    SemanticEmbeddingIndex,
    is_clean_gemini_text_model,
    is_quota_backed_gemini_text_model,
)
from app.llm.providers.gemini import GeminiProvider
from app.llm.types import CompletionRequest, LLMMessage


def test_gemini_model_filters() -> None:
    assert is_quota_backed_gemini_text_model("gemini-4-hydrogen")
    assert is_quota_backed_gemini_text_model("gemini-3.8-flash")
    assert is_quota_backed_gemini_text_model("gemini-3.6-flash")
    assert is_quota_backed_gemini_text_model("gemini-3.5-flash-lite")
    assert is_quota_backed_gemini_text_model("gemini-3.1-flash-lite")
    assert is_quota_backed_gemini_text_model("gemini-3-flash-preview")
    assert is_quota_backed_gemini_text_model("gemma-4-31b-it")
    assert is_quota_backed_gemini_text_model("gemma-4-26b-a4b-it")

    # 0-quota, legacy, batch, free, media models must be excluded
    assert not is_quota_backed_gemini_text_model("gemini-3.1-pro-preview")
    assert not is_quota_backed_gemini_text_model("gemini-4-neon")
    assert not is_quota_backed_gemini_text_model("gemini-2.0-flash")
    assert not is_quota_backed_gemini_text_model("gemini-1.5-pro")
    assert not is_quota_backed_gemini_text_model("gemma-3-27b-it")
    assert not is_quota_backed_gemini_text_model("gemini-3.8-flash:batch")
    assert not is_quota_backed_gemini_text_model("gemini-3.8-flash:free")
    assert not is_quota_backed_gemini_text_model("gemini-3.8-flash-tts")
    assert not is_quota_backed_gemini_text_model("lyria-3-pro")
    assert not is_quota_backed_gemini_text_model("gemini-embedding-2-preview")

    # Paid text models pass clean filter when quota-only is disabled
    assert is_clean_gemini_text_model("gemini-3.1-pro-preview")
    assert not is_clean_gemini_text_model("gemini-2.0-flash")
    assert not is_clean_gemini_text_model("gemini-3.8-flash:batch")


@pytest.mark.asyncio
async def test_gemini_provider_auto_rotates_on_429() -> None:
    seen_models: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        model_part = path.split("/models/")[1].split(":")[0]
        seen_models.append(model_part)
        if model_part == "gemini-4-hydrogen":
            return httpx.Response(429, json={"error": {"message": "Quota exceeded"}})
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {"parts": [{"text": "Rotated OK"}]},
                        "finishReason": "STOP",
                    }
                ],
                "usageMetadata": {
                    "promptTokenCount": 12,
                    "candidatesTokenCount": 4,
                },
            },
        )

    provider = GeminiProvider(
        key_getter=lambda: "AIza-test-key",
        transport=httpx.MockTransport(handler),
        auto_rotate_quota_fn=lambda: True,
    )
    req = CompletionRequest(
        model="gemini-4-hydrogen",
        messages=[LLMMessage(role="user", content="hello")],
        max_tokens=32,
    )
    resp = await provider.complete(req)

    assert resp.text == "Rotated OK"
    assert resp.model == "gemini-3.8-flash"
    assert seen_models == ["gemini-4-hydrogen", "gemini-3.8-flash"]


@pytest.mark.asyncio
async def test_semantic_embedding_index_caches_and_ranks(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    (project / "auth.py").write_text("def verify_jwt_token(): return True\n", encoding="utf-8")
    (project / "styles.css").write_text("body { color: red; }\n", encoding="utf-8")

    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        body = request.content.decode("utf-8")
        vec = (
            [1.0, 0.0, 0.0]
            if "verify_jwt_token" in body or "giris" in body
            else [0.0, 1.0, 0.0]
        )
        return httpx.Response(200, json={"embedding": {"values": vec}})

    db_path = tmp_path / "semantic_embeddings.db"
    idx = SemanticEmbeddingIndex(db_path)

    res1 = await idx.sync_and_search(
        repo_root=project,
        query="giris dogrulama token",
        api_key="AIza-test",
        top_k=2,
        transport=httpx.MockTransport(handler),
    )
    first_calls = call_count
    res2 = await idx.sync_and_search(
        repo_root=project,
        query="giris dogrulama token",
        api_key="AIza-test",
        top_k=2,
        transport=httpx.MockTransport(handler),
    )

    assert res1.indexed_files == 2
    assert res2.indexed_files == 2
    assert res2.newly_embedded == 0
    assert res1.hits[0].path == "auth.py"
    assert res2.hits[0].path == "auth.py"
    assert call_count == first_calls + 1


def test_google_pro_status_endpoint(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    runtime = build_runtime(
        Settings(),
        dirs=ensure_data_dirs(data_dir),
        overrides=RuntimeOverrides(
            token="test-token-123456789012345678901234",
        ),
    )
    headers = {"Authorization": "Bearer test-token-123456789012345678901234"}
    with TestClient(runtime.app, base_url="http://127.0.0.1:8420") as client:
        resp = client.get("/api/google-pro/status", headers=headers)
    assert resp.status_code == 200
    body = resp.json()
    assert isinstance(body["gemini_key_set"], bool)
    assert body["gemini_quota_only_models"] is True
    assert body["gemini_auto_rotate_quota"] is True
    assert any(m["id"] == "gemini-4-hydrogen" for m in body["quota_models"])
