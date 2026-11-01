"""Demo of worker dispatch loop, completion detection, push protection, and spooling."""

from __future__ import annotations

import asyncio
import http.server
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

# Ensure backend directory is in sys.path
_ROOT = Path(__file__).resolve().parent.parent
_BACKEND = _ROOT / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from app.git.completion import CompletionDetector, CompletionSignal, handoff_path
from app.git.hooks import generate_secret, install_hooks
from app.git.push import GladronPusher
from app.git.repo import GitRepo
from app.git.webhook import GitEvent, ReplayCache, verify_webhook
from app.git.worktree import RepoOps
from app.workers.base import TaskPackage, WorkerState
from app.workers.generic_cli import CliManifest, GenericCliAdapter
from app.workers.registry import AdapterRegistry


def find_free_port() -> int:
    """Bind to an ephemeral port on 127.0.0.1 to obtain a free port number."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class WebhookServer:
    """Threaded HTTP server verifying and feeding incoming Git event webhooks."""

    def __init__(
        self,
        port: int,
        secret: str,
        project_id: str,
        detector: CompletionDetector,
    ) -> None:
        self.port = port
        self.secret = secret
        self.project_id = project_id
        self.detector = detector
        self.replay = ReplayCache()
        self.last_event: GitEvent | None = None

        parent = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                _ = (format, args)
                return None

            def do_POST(self) -> None:
                if self.path != "/api/webhooks/git-event":
                    self.send_response(404)
                    self.end_headers()
                    return

                try:
                    length = int(self.headers.get("Content-Length", 0))
                    body = self.rfile.read(length)
                    sig = self.headers.get("X-Gladron-Signature", "")
                    pid_hdr = self.headers.get("X-Gladron-Project", "")

                    event = verify_webhook(
                        secret=parent.secret,
                        body=body,
                        signature=sig,
                        project_header=pid_hdr,
                        now=time.time(),
                        replay=parent.replay,
                    )
                    parent.last_event = event
                    parent.detector.feed_git_event(event)

                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"status":"ok"}')
                except Exception:
                    self.send_response(400)
                    self.end_headers()
                    self.wfile.write(b'{"error":"invalid_webhook"}')

        self.httpd = http.server.HTTPServer(("127.0.0.1", self.port), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3.0)


async def run_demo() -> None:
    current_step = "init"
    temp_obj = tempfile.TemporaryDirectory()
    temp_dir = Path(temp_obj.name)

    try:
        # Step 1: Create git repo with base branch and bare remote
        current_step = "create_git_repo"
        remote_dir = temp_dir / "remote.git"
        subprocess.run(["git", "init", "--bare", str(remote_dir)], check=True, capture_output=True)

        local_dir = temp_dir / "repo"
        local_dir.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-b", "main", str(local_dir)], check=True, capture_output=True)
        repo = GitRepo(local_dir)
        repo.run("config", "user.name", "GladronDemo")
        repo.run("config", "user.email", "demo@gladron.local")

        readme = local_dir / "README.md"
        readme.write_text("# Demo Project\n", encoding="utf-8")
        repo.run("add", ".")
        repo.run("commit", "-m", "initial commit")
        repo.run("remote", "add", "origin", str(remote_dir))
        repo.run("push", "-u", "origin", "main")
        print("Step 1: Git repository with main branch and remote origin initialized.")

        # Step 2: Install hooks and start webhook server with CompletionDetector
        current_step = "install_hooks_and_webhook_server"
        project_id = "0123456789abcdef0123456789abcdef"
        hmac_secret = generate_secret()
        push_token = generate_secret()

        signals: list[CompletionSignal] = []
        detector = CompletionDetector(
            on_signal=signals.append,
            on_probe=lambda p, a: None,
            on_stall=lambda p, m, a: None,
        )

        port = find_free_port()
        webhook_url = f"http://127.0.0.1:{port}/api/webhooks/git-event"
        server = WebhookServer(port, hmac_secret, project_id, detector)
        server.start()

        install_hooks(
            repo,
            project_id=project_id,
            webhook_url=webhook_url,
            secret=hmac_secret,
            push_token=push_token,
        )
        print("Step 2: Webhook listener started and Git hooks installed.")

        # Step 3: Create module branch + checkpoint and a worktree
        current_step = "create_branch_and_worktree"
        repo_ops = RepoOps(repo)
        branch_name = repo_ops.create_module_branch(base_branch="main", order_index=1, title="demo")
        baseline_sha = repo.rev_parse("main")

        worktree_dir = temp_dir / "worktree"
        repo.run("worktree", "add", str(worktree_dir), branch_name)

        detector.watch(
            project_id=project_id,
            worktree=worktree_dir,
            module_order=1,
            attempt=1,
            branch=branch_name,
            baseline_sha=baseline_sha,
        )
        print(f"Step 3: Created branch {branch_name} and checked out worktree.")

        # Step 4: Dispatch task through AdapterRegistry with GenericCliAdapter running fake_worker in mode ok
        current_step = "dispatch_worker_task"
        fake_worker_script = _BACKEND / "tests" / "support" / "fake_worker.py"
        manifest = CliManifest(
            name="fake_worker",
            command=(
                sys.executable,
                str(fake_worker_script),
                "--task",
                "{prompt_file}",
                "--repo",
                "{cwd}",
                "--mode",
                "ok",
                "--module-order",
                "1",
                "--attempt",
                "1",
            ),
            prompt_via="file",
            cwd_mode="process_cwd",
            quota_patterns=(),
            auth_patterns=(),
            version_args=(sys.executable, "-V"),
            timeout_s=60.0,
        )
        adapter = GenericCliAdapter(manifest)
        registry = AdapterRegistry({"fake_worker": adapter}, priority=["fake_worker"])

        prompt_dir = worktree_dir / ".gladron" / "tasks"
        prompt_dir.mkdir(parents=True, exist_ok=True)
        prompt_file = prompt_dir / "mod-1.md"
        prompt_file.write_text("# Module 1 Prompt\nMarker: demo-prompt-exec\n", encoding="utf-8")

        handoff_file = handoff_path(worktree_dir, 1)
        task = TaskPackage(
            task_id="demo_task_1",
            project_id=project_id,
            module_id="mod_1",
            module_order=1,
            attempt=1,
            prompt_text="# Module 1 Prompt\nMarker: demo-prompt-exec\n",
            prompt_path=prompt_file,
            cwd=worktree_dir,
            timeout_s=60.0,
            handoff_path=handoff_file,
            context_sha256="0" * 64,
            branch=branch_name,
        )

        _, handle = await registry.dispatch_with_fallback(task)
        # Poll until worker process finishes
        for _ in range(50):
            poll = await adapter.poll(handle)
            if poll.state in (WorkerState.FINISHED, WorkerState.FAILED):
                break
            await asyncio.sleep(0.1)
        print("Step 4: Worker dispatched and executed in mode 'ok'.")

        # Step 5: Wait for completion signals (commit via webhook AND handoff file) and check dedupe
        current_step = "verify_completion_signals"
        for _ in range(30):
            if any(s.kind == "commit" for s in signals):
                break
            await asyncio.sleep(0.1)

        # Ensure handoff notification is delivered
        if handoff_file.is_file():
            detector.notify_fs_activity(project_id, handoff_file)

        signal_kinds = [s.kind for s in signals]
        print(f"Step 5: Completion signals arrived: {signal_kinds}")
        if "commit" not in signal_kinds or "handoff" not in signal_kinds:
            raise RuntimeError(f"Expected both commit and handoff signals, got {signal_kinds}")

        # Deduplication check: feeding duplicate git event should be ignored
        count_before = len(signals)
        if server.last_event is not None:
            detector.feed_git_event(server.last_event)
        count_after = len(signals)
        print(
            f"Step 5 Dedupe result: {count_before} signals before dedupe probe, "
            f"{count_after} after (deduplication active)."
        )
        if count_after != count_before:
            raise RuntimeError("Duplicate completion signal was not suppressed")

        # Step 6: Run fake worker in mode push -> verify rejection by pre-push guard
        current_step = "verify_push_guard_rejection"
        push_run = subprocess.run(
            [
                sys.executable,
                str(fake_worker_script),
                "--task",
                str(prompt_file),
                "--repo",
                str(worktree_dir),
                "--mode",
                "push",
                "--module-order",
                "1",
            ],
            capture_output=True,
            text=True,
        )
        output_text = (push_run.stderr + push_run.stdout).strip()
        if push_run.returncode == 0:
            raise RuntimeError("Expected fake worker in mode 'push' to be rejected by pre-push guard")
        if "gladron: pushing gladron/* refs is reserved for the Brain" not in output_text:
            raise RuntimeError(f"Expected pre-push rejection message, got: {output_text}")

        print("Step 6: Push to remote was REJECTED by pre-push guard:")
        print(f"       '{output_text}'")
        print(
            "       Caveat: git push --no-verify bypasses client-side pre-push hooks; "
            "the push guard is a safety check and workers must not hold push credentials."
        )

        # Step 7: Run GladronPusher.push with token -> prints success
        current_step = "verify_gladron_pusher_success"
        pusher = GladronPusher(repo, base_branch="main")
        push_result = pusher.push(branch_name, remote="origin")
        if push_result.returncode != 0:
            raise RuntimeError(f"GladronPusher failed to push: {push_result.stderr}")
        print(f"Step 7: GladronPusher.push succeeded (returncode {push_result.returncode}).")

        # Step 8: Stop webhook server (Gladron 'down') and run mode ok again -> commit succeeds & spool exists
        current_step = "verify_spooling_when_gladron_down"
        server.stop()

        down_run = subprocess.run(
            [
                sys.executable,
                str(fake_worker_script),
                "--task",
                str(prompt_file),
                "--repo",
                str(worktree_dir),
                "--mode",
                "ok",
                "--module-order",
                "1",
                "--attempt",
                "2",
            ],
            capture_output=True,
            text=True,
        )
        if down_run.returncode != 0:
            raise RuntimeError(f"Worker commit failed when Gladron was down: {down_run.stderr}")

        spool_dir = repo.git_common_dir() / "gladron-spool"
        spool_files = list(spool_dir.glob("*.json")) if spool_dir.is_dir() else []
        if not spool_files:
            raise RuntimeError(f"Expected spool files in {spool_dir}, found none")

        print(
            f"Step 8: Gladron offline spooling verified: commit succeeded and "
            f"spool file created ({spool_files[0].name})."
        )

        detector.unwatch(project_id)
        print("DEMO OK")
        sys.exit(0)

    except Exception as exc:
        print(f"DEMO FAILED: {current_step} ({exc})", file=sys.stderr)
        sys.exit(1)
    finally:
        temp_obj.cleanup()


def main() -> None:
    asyncio.run(run_demo())


if __name__ == "__main__":
    main()
