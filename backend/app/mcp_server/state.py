"""Thread-safe state registry and ActiveTask models for Gladron MCP server."""

from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.core.errors import NotFoundError, ValidationFailure
from app.core.redactor import get_redactor
from app.memory.actor import UserActor


@dataclass
class ActiveTask:
    """Active task package tracked by the MCP server."""

    project_id: str
    module_order: int
    attempt: int
    worktree: Path
    prompt_path: Path
    handoff_path: Path
    rules_text: str
    created_at: datetime
    canceled: bool = False
    token_sha256: str | None = None

    def to_json(self) -> str:
        """Serialize ActiveTask to JSON string."""
        data = {
            "project_id": self.project_id,
            "module_order": self.module_order,
            "attempt": self.attempt,
            "worktree": str(self.worktree),
            "prompt_path": str(self.prompt_path),
            "handoff_path": str(self.handoff_path),
            "rules_text": self.rules_text,
            "created_at": self.created_at.isoformat(),
            "canceled": self.canceled,
            "token_sha256": self.token_sha256,
        }
        return json.dumps(data)

    @classmethod
    def from_json(cls, text: str) -> ActiveTask:
        """Deserialize ActiveTask from JSON string."""
        data = json.loads(text)
        return cls(
            project_id=str(data["project_id"]),
            module_order=int(data["module_order"]),
            attempt=int(data["attempt"]),
            worktree=Path(data["worktree"]),
            prompt_path=Path(data["prompt_path"]),
            handoff_path=Path(data["handoff_path"]),
            rules_text=str(data["rules_text"]),
            created_at=datetime.fromisoformat(data["created_at"]),
            canceled=bool(data.get("canceled", False)),
            token_sha256=str(data["token_sha256"]) if data.get("token_sha256") else None,
        )


@dataclass
class WorkerQuestion:
    """Question submitted by worker to the Brain or human operator."""

    id: str
    project_id: str
    text: str
    asked_at: datetime
    answer: str | None = None


class McpState:
    """Thread-safe registry managing active task state and worker questions."""

    def __init__(self) -> None:
        self._lock: threading.Lock = threading.Lock()
        self._active: dict[str, ActiveTask] = {}
        self._questions: list[WorkerQuestion] = []
        self._task_question_counts: dict[tuple[str, int, int], int] = {}

    def set_active(self, task: ActiveTask) -> None:
        """Register active task for the given project."""
        with self._lock:
            self._active[task.project_id] = task

    def clear(self, project_id: str) -> None:
        """Clear active task for the given project."""
        with self._lock:
            self._active.pop(project_id, None)

    def get(self, project_id: str) -> ActiveTask | None:
        """Get active task for project if registered."""
        with self._lock:
            return self._active.get(project_id)

    @property
    def questions(self) -> list[WorkerQuestion]:
        """Return shallow copy of all worker questions."""
        with self._lock:
            return list(self._questions)

    def ask(self, project_id: str, text: str) -> str:
        """Record worker question with redaction, enforcing max 2000 chars and 10 per task."""
        if len(text) > 2000:
            raise ValidationFailure(f"question length {len(text)} exceeds 2000 characters")

        redacted_text = get_redactor().redact(text)

        with self._lock:
            task = self._active.get(project_id)
            task_key = (
                (project_id, task.module_order, task.attempt)
                if task is not None
                else (project_id, 0, 0)
            )
            count = self._task_question_counts.get(task_key, 0)
            if count >= 10:
                raise ValidationFailure("question rate limit exceeded: max 10 questions per task")

            self._task_question_counts[task_key] = count + 1
            qid = f"q_{uuid.uuid4().hex[:12]}"
            question = WorkerQuestion(
                id=qid,
                project_id=project_id,
                text=redacted_text,
                asked_at=datetime.now(UTC),
                answer=None,
            )
            self._questions.append(question)
            return qid

    def answer(
        self,
        question_id: str,
        text: str,
        *,
        actor: UserActor | None = None,
    ) -> None:
        """Provide answer to question; human answers require a valid UserActor."""
        if actor is not None and not isinstance(actor, UserActor):
            raise ValidationFailure(f"actor must be a UserActor, got {type(actor).__name__}")

        with self._lock:
            for q in self._questions:
                if q.id == question_id:
                    q.answer = text
                    return

            raise NotFoundError(f"question {question_id} not found")

    def pending_questions(self, project_id: str) -> list[WorkerQuestion]:
        """Return list of unanswered questions for the given project."""
        with self._lock:
            return [q for q in self._questions if q.project_id == project_id and q.answer is None]
