"""Antigravity PreInvocation & Stop lifecycle hook with invocationNum==0 gate & Stop dedup (V8-P4)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import sys
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Final

_DEFAULT_MAX_INVOCATIONS: Final[int] = 40


def _state_dir() -> Path:
    raw = os.environ.get("GLADRON_HOOK_STATE_DIR", "").strip()
    if raw:
        p = Path(raw)
    else:
        root = os.environ.get("GLADRON_PROJECT_ROOT", "").strip()
        p = (Path(root) / ".gladron" / "hook_state") if root else (Path.cwd() / ".gladron" / "hook_state")
    p.mkdir(parents=True, exist_ok=True)
    return p


def _log_hook(msg: str) -> None:
    with (
        contextlib.suppress(OSError),
        (_state_dir() / "hooks.log").open("a", encoding="utf-8", newline="\n") as fh,
    ):
        fh.write(f"[invocation_breaker] {msg}\n")


@contextlib.contextmanager
def _lock_file(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+b")
    locked = False
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            if lock_path.stat().st_size == 0:
                fh.write(b"0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
            locked = True
        yield
    finally:
        if locked and sys.platform == "win32":
            import msvcrt

            with contextlib.suppress(OSError):
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        fh.close()


def _atomic_write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{uuid.uuid4().hex}"
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(path)


def _handle_pre_invocation(event: dict[str, object]) -> dict[str, object]:
    raw_num = event.get("invocationNum", event.get("invocation_num", 0))
    inv_num = int(raw_num) if isinstance(raw_num, int) and not isinstance(raw_num, bool) else 0

    max_inv_env = os.environ.get("GLADRON_MAX_INVOCATIONS", str(_DEFAULT_MAX_INVOCATIONS)).strip()
    max_inv = int(max_inv_env) if max_inv_env.isdigit() else _DEFAULT_MAX_INVOCATIONS
    if inv_num >= max_inv:
        return {
            "decision": "stop",
            "reason": f"Invocation ceiling ({max_inv}) reached; halting to prevent runaway quota burn.",
        }

    # V3.18/V3.19: Reset dedup state on compaction/checkpoint; inject once per conversationId
    conv_id = str(event.get("conversationId") or event.get("conversation_id") or "").strip()
    is_compacted = bool(
        event.get("compacted") is True or str(event.get("event") or "").lower() == "checkpoint"
    )
    if conv_id:
        sdir = _state_dir()
        conv_key = hashlib.sha256(conv_id.encode("utf-8")).hexdigest()[:16]
        conv_state = sdir / f"conv_start_{conv_key}.json"
        if is_compacted:
            with contextlib.suppress(OSError):
                conv_state.unlink(missing_ok=True)
        elif inv_num != 0 or conv_state.is_file():
            return {}
        _atomic_write_json(conv_state, {"conversation_id": conv_id, "inv": inv_num})
    elif inv_num != 0:
        return {}

    reminder = os.environ.get(
        "GLADRON_EPHEMERAL_REMINDER",
        "Gladron V8 Guardrail: Stay within scoped target files, use bounded reads (<=120 lines) "
        "or gladron_read_outline, never weaken tests, and never run git push.",
    ).strip()
    if not reminder:
        return {}
    return {"injectSteps": [{"ephemeralMessage": reminder}]}


def _handle_stop(event: dict[str, object]) -> dict[str, object]:
    session_id = str(event.get("session_id") or event.get("conversation_id") or "default")
    stop_reason = str(event.get("stop_reason") or event.get("reason") or "idle")
    turn_count = str(event.get("turn_count") or event.get("invocationNum") or "0")
    digest = hashlib.sha256(f"{session_id}|{stop_reason}|{turn_count}".encode()).hexdigest()[:16]

    sdir = _state_dir()
    digests_path = sdir / "stop_digests.json"
    lock_path = sdir / "stop_digests.lock"
    duplicate = False

    with _lock_file(lock_path):
        seen: list[str] = []
        if digests_path.is_file():
            with contextlib.suppress(OSError, json.JSONDecodeError):
                loaded = json.loads(digests_path.read_text(encoding="utf-8"))
                if isinstance(loaded, list):
                    seen = [str(x) for x in loaded]
        if digest in seen:
            duplicate = True
        else:
            seen.append(digest)
            _atomic_write_json(digests_path, seen[-200:])

    out: dict[str, object] = {"decision": "stop"}
    if duplicate:
        out["deduplicated"] = True
    return out


def evaluate_lifecycle_event(event: dict[str, object]) -> dict[str, object]:
    """Dispatch PreInvocation or Stop hook event."""
    if os.environ.get("GLADRON_HOOK_RECURSION") == "1":
        return {}
    hook_name = str(event.get("hook") or event.get("event") or "").strip().lower()
    if hook_name == "stop" or event.get("fullyIdle") is True:
        return _handle_stop(event)
    return _handle_pre_invocation(event)


def main() -> int:
    try:
        raw_bytes = sys.stdin.buffer.read()
        raw_text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
        event = json.loads(raw_text) if raw_text else {}
        if not isinstance(event, dict):
            sys.stdout.write("{}\n")
            return 0
        out = evaluate_lifecycle_event(event)
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return 0
    except Exception as exc:
        _log_hook(f"Recovered from error: {exc}")
        sys.stdout.write("{}\n")
        sys.stdout.flush()
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
