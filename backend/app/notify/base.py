"""Base notification models, templates, builder, and notifier protocols."""

from __future__ import annotations

import logging
import time
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Final, Literal, Protocol

from app.core.errors import ValidationFailure

logger = logging.getLogger(__name__)

NotificationKind = Literal[
    "module_passed",
    "halted",
    "infra_blocked",
    "quota_paused",
    "decision_needed",
    "plan_ready",
]

TEXTS: Final[Mapping[str, str]] = {
    "module_passed": "✅ Gladron: Module {n} ({title}) passed all checks — ready for your command.",
    "halted": "🛑 Gladron: Module {n} failed {attempts}/5 attempts — human intervention required.",
    "infra_blocked": "⚠️ Gladron: Module {n} is blocked — the worker is unreachable ({adapter}).",
    "quota_paused": "⏸ Gladron: paused until {resume_at} — provider quota reached.",
    "decision_needed": "❓ Gladron: your decision is needed ({what}).",
    "plan_ready": "📋 Gladron: the plan is ready for review ({count} modules).",
}


def _clean_text(s: str, max_len: int = 200) -> str:
    """Strip control characters (C0, C1, and Unicode category Cc) and truncate to max_len."""
    cleaned = "".join(
        c
        for c in s
        if not (ord(c) < 32 or ord(c) == 127 or unicodedata.category(c) == "Cc")
    )
    return cleaned[:max_len]


@dataclass(frozen=True, slots=True)
class Notification:
    """A user-facing notification signal with optional interactive action."""

    kind: NotificationKind
    title: str
    body: str
    project_id: str
    module_order: int | None
    urgent: bool
    action_label: str | None
    action_id: str | None


def build_notification(kind: NotificationKind, project_id: str, **fields: object) -> Notification:
    """Build a typed Notification from a template and keyword arguments.

    Titles and bodies are limited to 200 characters and have control characters stripped.
    'module_passed' automatically carries Continue / approve_next action.
    'halted' is marked urgent.
    """
    template = TEXTS.get(kind)
    if template is None:
        raise ValidationFailure(f"Unknown notification kind: {kind!r}")

    fmt_fields: dict[str, object] = dict(fields)

    raw_order = fmt_fields.get("module_order")
    if raw_order is None and "n" in fmt_fields:
        raw_order = fmt_fields["n"]

    module_order: int | None = None
    if isinstance(raw_order, (int, str)):
        try:
            module_order = int(raw_order)
        except (ValueError, TypeError):
            module_order = None

    if "n" not in fmt_fields and module_order is not None:
        fmt_fields["n"] = module_order

    try:
        raw_body = template.format(**fmt_fields)
    except KeyError as exc:
        raise ValidationFailure(f"Missing required field for notification {kind!r}: {exc}") from exc

    body = _clean_text(raw_body, max_len=200)

    raw_title = fields.get("notification_title")
    if raw_title is None:
        raw_title = fields.get("title")
    if raw_title is None:
        raw_title = "Gladron"
    title = _clean_text(str(raw_title), max_len=200)

    if kind == "module_passed":
        action_label: str | None = "Continue"
        action_id: str | None = "approve_next"
    else:
        raw_action_label = fields.get("action_label")
        raw_action_id = fields.get("action_id")
        action_label = str(raw_action_label) if raw_action_label is not None else None
        action_id = str(raw_action_id) if raw_action_id is not None else None

    urgent = True if kind == "halted" else bool(fields.get("urgent", False))

    return Notification(
        kind=kind,
        title=title,
        body=body,
        project_id=str(project_id),
        module_order=module_order,
        urgent=urgent,
        action_label=action_label,
        action_id=action_id,
    )


class Notifier(Protocol):
    """Protocol for delivering user notifications."""

    def notify(self, notification: Notification) -> bool:
        """Deliver the notification. Return True on success, False on failure or suppression."""
        ...


class RateLimitedNotifier(Notifier):
    """Wraps a notifier to drop duplicate notifications within a sliding window."""

    def __init__(
        self,
        notifier: Notifier,
        *,
        window_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._notifier = notifier
        self._window_s = max(0.0, float(window_s))
        self._clock = clock
        self._history: dict[tuple[str, NotificationKind, int | None], float] = {}

    def notify(self, notification: Notification) -> bool:
        now = self._clock()
        key = (notification.project_id, notification.kind, notification.module_order)

        last = self._history.get(key)
        if last is not None and (now - last) < self._window_s:
            logger.debug(
                "Rate limit active: dropped duplicate notification %s for %s",
                notification.kind,
                notification.project_id,
            )
            return False

        if len(self._history) > 1000:
            cutoff = now - self._window_s
            self._history = {k: ts for k, ts in self._history.items() if ts >= cutoff}

        self._history[key] = now
        return self._notifier.notify(notification)


class CompositeNotifier(Notifier):
    """Dispatches notifications to multiple notifiers with error isolation."""

    def __init__(self, notifiers: Iterable[Notifier]) -> None:
        self._notifiers = list(notifiers)

    def notify(self, notification: Notification) -> bool:
        if not self._notifiers:
            return True

        any_success = False
        for notifier in self._notifiers:
            try:
                ok = notifier.notify(notification)
                if ok:
                    any_success = True
                else:
                    logger.warning("Notifier %r returned False for %s", notifier, notification.kind)
            except Exception as exc:
                logger.exception(
                    "Notifier %r raised exception for %s: %s",
                    notifier,
                    notification.kind,
                    exc,
                )
        return any_success
