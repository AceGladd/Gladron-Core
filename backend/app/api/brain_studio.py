"""FastAPI router for Gladron Brain Studio (fleet, 6-IDE sync, tech radar, SSE verify-until-GREEN)."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess  # nosec B404
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import ConfigDict, Field

from app.audit.phase_a import run_phase_a_scan
from app.audit.phase_b import apply_finding_patch
from app.brain_studio.pipeline import BrainStudioPipeline
from app.brain_studio.verifier import verify_project_live
from app.core.auth import TicketStore, TokenAuth
from app.core.edge_binary import resolve_edge_binary
from app.core.errors import AuthError
from app.core.middleware import make_auth_dependency
from app.core.security import SecretVault
from app.core.types import FrozenModel
from app.llm.factory import VAULT_KEY_NAMES
from app.llm.model_sync import is_cli_provider_available
from app.llm.registry import DEFAULT_OVERRIDES_PATH, ModelRegistry, load_overrides
from app.llm.types import ModelInfo, ProviderClient
from app.sync.compiler import ALL_IDES, IdeName
from app.sync.fleet import FleetManager


class AttachProjectRequest(FrozenModel):
    """Request payload attaching a local repository to the Gladron Brain fleet."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    repo_root: str
    name: str | None = None
    selected_ides: list[IdeName] = Field(default_factory=lambda: list(ALL_IDES))
    companion_enabled: bool = False


class RunPipelineRequest(FrozenModel):
    """Request payload launching the blocking Verify-Until-GREEN pipeline."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_phase_b: bool = True
    selected_ides: list[IdeName] | None = None
    companion_enabled: bool | None = None
    model_id: str | None = None
    effort_tier: str | None = None


_PROVIDER_ORDER: tuple[str, ...] = (
    "anthropic",
    "openai",
    "gemini",
    "codex_cli",
    "claude_cli",
    "deepseek",
    "zhipu",
    "ollama",
    "xai",
    "mistral",
    "qwen",
    "groq",
    "meta",
    "openrouter",
)
_PROVIDER_RANK: dict[str, int] = {name: idx for idx, name in enumerate(_PROVIDER_ORDER)}
_BANNED_BRAIN_PROVIDERS: frozenset[str] = frozenset({"antigravity_cli"})
_EXCLUDED_GEMINI_MODEL_MARKERS: tuple[str, ...] = (
    "antigravity",
    "tts",
    "image",
    "imagen",
    "veo",
    "embedding",
    "lyria",
    "robotics",
    "computer-use",
    "banana",
    "deep-research",
)
_MAX_OPENROUTER_MODELS = 25


class ApplyFindingRequest(FrozenModel):
    """Explicit user approval payload applying a finding fix."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    replacement_content: str


class RecallRequest(FrozenModel):
    """3-tier live memory recall query payload."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    query: str
    mode: str = "search"
    ids: list[str] = Field(default_factory=list)
    limit: int = 6


def _index_dir_for(repo_root: Path) -> Path:
    key = repo_root.resolve().as_posix().lower()
    repo_hash = hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
    local = os.environ.get("LOCALAPPDATA", "")
    base = Path(local) if local else (Path.home() / ".gladron-local")
    return base / "Gladron" / "indexes" / repo_hash


def _verify_sse_auth(
    request: Request, token_auth: TokenAuth, ticket_store: TicketStore, ticket: str | None
) -> None:
    auth_header = request.headers.get("authorization", "")
    if auth_header.startswith("Bearer "):
        token = auth_header[7:].strip()
        if token_auth.verify(token):
            return
    if ticket and ticket_store.consume(ticket):
        return
    raise AuthError("Unauthorized SSE stream request")


def build_brain_studio_router(
    *,
    token_auth: TokenAuth,
    ticket_store: TicketStore,
    fleet: FleetManager,
    pipeline: BrainStudioPipeline,
    model_registry: ModelRegistry | None = None,
    vault: SecretVault | None = None,
    providers: Mapping[str, ProviderClient] | None = None,
    folder_picker: Callable[[], Path | None] | None = None,
) -> APIRouter:
    """Build `/api/brain/*` router for Panel 1 (`Gladron Brain` Studio)."""
    auth_dep = Depends(make_auth_dependency(token_auth))
    router = APIRouter(prefix="/api/brain", tags=["brain-studio"])

    @router.get("/fleet", dependencies=[auth_dep])
    async def get_fleet() -> dict[str, object]:
        projects = [p.model_dump(mode="json") for p in fleet.list_projects()]
        return {"projects": projects}

    @router.post("/projects/attach", dependencies=[auth_dep])
    async def attach_project(body: AttachProjectRequest) -> dict[str, object]:
        def _attach() -> dict[str, object]:
            repo = Path(body.repo_root).expanduser()
            if not repo.is_dir():
                raise HTTPException(
                    status_code=400, detail=f"Repository directory not found: {body.repo_root}"
                )
            proj = fleet.attach_project(
                repo,
                name=body.name,
                selected_ides=body.selected_ides,
                companion_enabled=body.companion_enabled,
            )
            return proj.model_dump(mode="json")

        return await asyncio.to_thread(_attach)

    @router.delete("/projects/{project_id}", dependencies=[auth_dep])
    async def delete_project(project_id: str) -> dict[str, object]:
        removed = fleet.remove_project(project_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Project not found")
        return {"ok": True, "project_id": project_id}

    @router.post("/pick-folder", dependencies=[auth_dep])
    async def pick_folder() -> dict[str, object]:
        if folder_picker is None:
            return {"path": None, "note": "Manual path input available."}
        try:
            picked = await asyncio.to_thread(folder_picker)
        except Exception as exc:
            raise HTTPException(
                status_code=500, detail=f"Folder picker failed: {exc}"
            ) from exc
        return {"path": str(picked) if picked is not None else None}

    def _is_provider_configured(provider_id: str) -> bool:
        if vault is None and providers is None:
            return True
        if provider_id in _BANNED_BRAIN_PROVIDERS:
            return False
        client = providers.get(provider_id) if providers is not None else None
        if provider_id.endswith("_cli"):
            return client is not None and is_cli_provider_available(client)
        if vault is not None:
            vk = VAULT_KEY_NAMES.get(provider_id)
            if (vk is not None and vault.has(vk)) or vault.has(provider_id):
                return True
        if client is not None:
            is_avail_fn = getattr(client, "is_available", None)
            if callable(is_avail_fn):
                try:
                    return bool(is_avail_fn())
                except Exception:
                    return False
        return False

    def _list_configured_models() -> list[ModelInfo]:
        merged: dict[tuple[str, str], ModelInfo] = {}
        seed_keys: set[tuple[str, str]] = set()
        try:
            seed_models, _ = load_overrides(DEFAULT_OVERRIDES_PATH)
            for sm in seed_models:
                if sm.provider not in _BANNED_BRAIN_PROVIDERS:
                    merged[(sm.provider, sm.id)] = sm
                    seed_keys.add((sm.provider, sm.id))
        except Exception:
            seed_models = []
        if model_registry is not None:
            for rm in model_registry.list():
                if rm.provider in _BANNED_BRAIN_PROVIDERS:
                    continue
                if rm.provider == "gemini" and any(
                    marker in rm.id.lower() for marker in _EXCLUDED_GEMINI_MODEL_MARKERS
                ):
                    continue
                merged[(rm.provider, rm.id)] = rm

        configured_cache: dict[str, bool] = {}
        filtered: list[ModelInfo] = []
        for m in merged.values():
            if m.provider not in configured_cache:
                configured_cache[m.provider] = _is_provider_configured(m.provider)
            if configured_cache[m.provider]:
                filtered.append(m)

        return sorted(
            filtered,
            key=lambda m: (
                _PROVIDER_RANK.get(m.provider, 999),
                m.provider,
                0 if (m.provider, m.id) in seed_keys else 1,
                m.id,
            ),
        )

    @router.post("/projects/{project_id}/run", dependencies=[auth_dep])
    async def run_project_pipeline(project_id: str, body: RunPipelineRequest) -> dict[str, object]:
        if fleet.get_project(project_id) is None:
            raise HTTPException(status_code=404, detail="Project not found")

        effective_run_phase_b = body.run_phase_b
        effective_model_id = body.model_id
        configured_pairs: list[tuple[str, str]] | None = None

        if vault is not None or providers is not None:
            configured = await asyncio.to_thread(_list_configured_models)
            configured_pairs = [(m.provider, m.id) for m in configured]
            if not configured_pairs:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "AI provider required: configure an API key or CLI subscription in Settings "
                        "before running Deep Analyze & Integrate."
                    ),
                )
            effective_run_phase_b = True
            configured_providers = {p for p, _ in configured_pairs}
            if effective_model_id and effective_model_id != "deterministic-readonly":
                req_prov = (
                    effective_model_id.split(":", 1)[0].strip()
                    if ":" in effective_model_id
                    else ""
                )
                if req_prov and req_prov not in configured_providers:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Selected AI provider '{req_prov}' is not configured. "
                            "Add its API key or select an active model in Settings."
                        ),
                    )
            else:
                effective_model_id = f"{configured_pairs[0][0]}:{configured_pairs[0][1]}"

        state = pipeline.start_job(
            project_id,
            run_phase_b=effective_run_phase_b,
            selected_ides=body.selected_ides,
            companion_enabled=body.companion_enabled,
            model_id=effective_model_id,
            effort_tier=body.effort_tier,
            configured_models=configured_pairs,
        )
        return state.model_dump(mode="json")

    @router.get("/jobs/{job_id}/stream")
    async def stream_job(
        job_id: str,
        request: Request,
        ticket: str | None = Query(default=None),
    ) -> StreamingResponse:
        _verify_sse_auth(request, token_auth, ticket_store, ticket)
        if pipeline.get_job(job_id) is None:
            raise HTTPException(status_code=404, detail="Job not found")

        async def _events() -> AsyncIterator[str]:
            sent = 0
            while True:
                job = pipeline.get_job(job_id)
                if job is None:
                    break
                while sent < len(job.events):
                    ev = job.events[sent]
                    sent += 1
                    yield f"data: {json.dumps(ev.model_dump(mode='json'))}\n\n"
                if job.status in ("completed", "action_required", "failed", "cancelled"):
                    done_payload = json.dumps({"status": job.status, "awaiting_green": False})
                    yield f"event: done\ndata: {done_payload}\n\n"
                    break
                await asyncio.sleep(0.1)

        return StreamingResponse(_events(), media_type="text/event-stream")

    @router.post("/jobs/{job_id}/cancel", dependencies=[auth_dep])
    async def cancel_job(job_id: str) -> dict[str, object]:
        if not pipeline.cancel_job(job_id):
            raise HTTPException(status_code=404, detail="Job not found")
        return {"ok": True, "job_id": job_id}

    @router.get("/projects/{project_id}/health", dependencies=[auth_dep])
    async def get_project_health(project_id: str) -> dict[str, object]:
        proj = fleet.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        ledger = pipeline.get_health(project_id)
        if ledger is None:
            ledger = await asyncio.to_thread(
                verify_project_live,
                project_id,
                Path(proj.repo_root),
                proj.selected_ides,
                companion_enabled=proj.companion_enabled,
                phase_a=pipeline.get_phase_a(project_id),
                phase_b=pipeline.get_phase_b(project_id),
            )
            pipeline.set_health(project_id, ledger)
            fleet.mark_synced(project_id, health_status=ledger.overall_status)
        return ledger.model_dump(mode="json")

    @router.get("/projects/{project_id}/tech-radar", dependencies=[auth_dep])
    async def get_tech_radar(
        project_id: str,
        refresh: bool = Query(default=False),
    ) -> dict[str, object]:
        proj = fleet.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        cached = pipeline.get_phase_a(project_id)
        if cached is not None and not refresh:
            return cached.model_dump(mode="json")
        report = await asyncio.to_thread(
            run_phase_a_scan,
            Path(proj.repo_root),
            live_registries=refresh,
            include_code_intel=refresh,
        )
        return report.model_dump(mode="json")

    @router.get("/projects/{project_id}/findings", dependencies=[auth_dep])
    async def get_findings(project_id: str) -> dict[str, object]:
        rep = pipeline.get_phase_b(project_id)
        if rep is None:
            return {"findings": [], "read_only_enforced": True}
        return rep.model_dump(mode="json")

    @router.post("/projects/{project_id}/findings/{finding_id}/apply", dependencies=[auth_dep])
    async def apply_finding(
        project_id: str,
        finding_id: str,
        body: ApplyFindingRequest,
    ) -> dict[str, object]:
        proj = fleet.get_project(project_id)
        rep = pipeline.get_phase_b(project_id)
        if proj is None or rep is None:
            raise HTTPException(status_code=404, detail="Project or findings not found")
        target = next((f for f in rep.findings if f.id == finding_id), None)
        if target is None:
            raise HTTPException(status_code=404, detail="Finding not found")
        ok, msg = await asyncio.to_thread(
            apply_finding_patch,
            Path(proj.repo_root),
            target,
            replacement_content=body.replacement_content,
        )
        if ok:
            pipeline.mark_finding_applied(project_id, finding_id)
        return {"ok": ok, "message": msg}

    @router.post("/projects/{project_id}/reverify", dependencies=[auth_dep])
    async def reverify_project(project_id: str) -> dict[str, object]:
        proj = fleet.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        ledger = await asyncio.to_thread(
            verify_project_live,
            project_id,
            Path(proj.repo_root),
            proj.selected_ides,
            companion_enabled=proj.companion_enabled,
            phase_a=pipeline.get_phase_a(project_id),
            phase_b=pipeline.get_phase_b(project_id),
        )
        pipeline.set_health(project_id, ledger)
        fleet.mark_synced(project_id, health_status=ledger.overall_status)
        return ledger.model_dump(mode="json")

    @router.post("/projects/{project_id}/rollback", dependencies=[auth_dep])
    async def rollback_project(project_id: str) -> dict[str, object]:
        ok = await asyncio.to_thread(fleet.rollback_project, project_id)
        if not ok:
            raise HTTPException(status_code=404, detail="No rollback snapshot available")
        return {"ok": True, "project_id": project_id}

    @router.post("/fleet/upgrade-all", dependencies=[auth_dep])
    async def upgrade_fleet() -> dict[str, object]:
        results = await asyncio.to_thread(fleet.upgrade_all)
        return {"results": {pid: res.model_dump(mode="json") for pid, res in results.items()}}

    @router.get("/projects/{project_id}/memory", dependencies=[auth_dep])
    async def get_project_memory(project_id: str) -> dict[str, object]:
        proj = fleet.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        brain_dir = Path(proj.repo_root) / ".devbrain"
        files: dict[str, str] = {}
        if brain_dir.is_dir():
            for p in sorted(brain_dir.rglob("*")):
                if any(part in (".runtime", ".legacy_migrated", "scripts") for part in p.parts):
                    continue
                if p.is_file() and p.suffix in (".md", ".json", ".jsonl"):
                    rel = p.relative_to(brain_dir).as_posix()
                    files[rel] = p.read_text(encoding="utf-8", errors="replace")[:20_000]
        return {"files": files}

    @router.post("/projects/{project_id}/recall", dependencies=[auth_dep])
    async def recall_project_memory(project_id: str, body: RecallRequest) -> dict[str, object]:
        proj = fleet.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        exe = resolve_edge_binary()
        if exe is None:
            raise HTTPException(status_code=503, detail="gladron-edge binary not available")
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "gladron_brain_recall",
                "arguments": body.model_dump(mode="json"),
            },
        }
        proc = await asyncio.to_thread(
            subprocess.run,
            [str(exe), "mcp", "--repo-root", proj.repo_root],
            input=json.dumps(req) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            raise HTTPException(status_code=502, detail="Recall call failed")
        parsed = json.loads(proc.stdout.splitlines()[0])
        return {"result": parsed.get("result", {})}

    @router.get("/projects/{project_id}/hook-logs", dependencies=[auth_dep])
    async def get_hook_logs(
        project_id: str,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, object]:
        proj = fleet.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        log_file = _index_dir_for(Path(proj.repo_root)) / "hook_decisions.jsonl"
        if not log_file.is_file():
            return {"logs": []}
        max_tail_bytes = 262_144
        file_size = log_file.stat().st_size
        with log_file.open("rb") as fh:
            if file_size > max_tail_bytes:
                fh.seek(file_size - max_tail_bytes)
                _ = fh.readline()  # discard partial leading line after seek
            raw_tail = fh.read().decode("utf-8", errors="replace")
        lines = [ln for ln in raw_tail.splitlines() if ln.strip()]
        entries: list[object] = []
        for ln in lines[-limit:]:
            try:
                entries.append(json.loads(ln))
            except ValueError:
                continue
        return {"logs": entries}

    @router.get("/projects/{project_id}/mcp-inspect", dependencies=[auth_dep])
    async def inspect_mcp(project_id: str) -> dict[str, object]:
        proj = fleet.get_project(project_id)
        if proj is None:
            raise HTTPException(status_code=404, detail="Project not found")
        exe = resolve_edge_binary()
        if exe is None:
            raise HTTPException(status_code=503, detail="gladron-edge binary not available")
        reqs = [
            {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "skills/list", "params": {}},
        ]
        proc = await asyncio.to_thread(
            subprocess.run,
            [str(exe), "mcp", "--repo-root", proj.repo_root],
            input="\n".join(json.dumps(r) for r in reqs) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=15,
            check=False,
        )
        by_id: dict[int, dict[str, object]] = {}
        for ln in proc.stdout.splitlines():
            trimmed = ln.strip()
            if not trimmed:
                continue
            try:
                parsed: object = json.loads(trimmed)
            except ValueError:
                continue
            if isinstance(parsed, dict):
                raw_id = parsed.get("id")
                raw_res = parsed.get("result")
                if isinstance(raw_id, int) and isinstance(raw_res, dict):
                    by_id[raw_id] = raw_res
        return {
            "discover": by_id.get(1, {}),
            "tools": by_id.get(2, {}).get("tools", []),
            "skills": by_id.get(3, {}).get("skills", []),
        }

    @router.get("/models", dependencies=[auth_dep])
    async def list_brain_models() -> dict[str, object]:
        ordered = await asyncio.to_thread(_list_configured_models)
        result: list[dict[str, object]] = []
        openrouter_count = 0
        for m in ordered:
            if m.provider == "openrouter":
                if openrouter_count >= _MAX_OPENROUTER_MODELS:
                    continue
                openrouter_count += 1
            d = m.model_dump(mode="json")
            d["display_name"] = d.get("display_name") or m.id
            result.append(d)
        return {"models": result}

    return router
