"""Windows toast and NTFY notification adapters."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Final
from urllib.parse import urlsplit

import httpx
from windows_toasts import InteractableWindowsToaster, Toast, ToastButton

from app.core.errors import ValidationFailure
from app.notify.base import Notification, Notifier

logger = logging.getLogger(__name__)

NON_SENSITIVE_KINDS: Final[frozenset[str]] = frozenset(
    {"module_passed", "halted", "infra_blocked", "quota_paused", "decision_needed", "plan_ready"}
)


class WindowsToastNotifier(Notifier):
    """Windows interactive toast notifier using windows_toasts."""

    def __init__(
        self,
        *,
        app_name: str = "Gladron",
        on_action: Callable[[str, str], None],
        toaster_factory: Callable[[str], object] | None = None,
    ) -> None:
        self._app_name = app_name
        self._on_action = on_action
        self._toaster_factory = toaster_factory
        self._toaster: object | None = None

    def _get_toaster(self) -> object:
        if self._toaster is None:
            if self._toaster_factory is not None:
                self._toaster = self._toaster_factory(self._app_name)
            else:
                self._toaster = InteractableWindowsToaster(self._app_name)
        return self._toaster

    def notify(self, notification: Notification) -> bool:
        """Display an interactive Windows toast notification."""
        try:
            toaster = self._get_toaster()
            toast = Toast(text_fields=[notification.title, notification.body])

            action_id = notification.action_id
            project_id = notification.project_id

            def _handle_activated(args: object = None) -> None:
                try:
                    target_action_id = action_id
                    if args is not None:
                        custom_arg = getattr(args, "arguments", None)
                        if custom_arg:
                            target_action_id = str(custom_arg)
                    if target_action_id is not None:
                        self._on_action(target_action_id, project_id)
                except Exception as exc:
                    logger.exception("Toast activation callback error: %s", exc)

            toast.on_activated = _handle_activated

            if action_id is not None:
                label = notification.action_label or action_id
                button = ToastButton(label, action_id)
                toast.AddAction(button)

            show_fn = getattr(toaster, "show_toast", None)
            if not callable(show_fn):
                raise RuntimeError(f"Toaster {toaster!r} has no callable show_toast method")
            show_fn(toast)
            return True
        except Exception as exc:
            logger.exception("WindowsToastNotifier failed to show toast: %s", exc)
            return False


class NtfyNotifier(Notifier):
    """Outbound-only NTFY notification publisher (disabled by default)."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        topic_url: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._enabled = enabled
        self._transport = transport
        if topic_url is not None:
            self._topic_url: str | None = self._validate_topic_url(topic_url)
        else:
            self._topic_url = None

        if self._enabled and not self._topic_url:
            raise ValidationFailure("topic_url is required when ntfy is enabled")

    @staticmethod
    def _validate_topic_url(url: str) -> str:
        parsed = urlsplit(url)
        if parsed.scheme.lower() != "https":
            raise ValidationFailure(f"ntfy topic_url must use https scheme: {url!r}")
        if not parsed.netloc:
            raise ValidationFailure(f"ntfy topic_url missing host: {url!r}")
        topic = parsed.path.strip("/")
        if not topic:
            raise ValidationFailure(f"ntfy topic_url missing topic name in path: {url!r}")
        return url

    def notify(self, notification: Notification) -> bool:
        """Publish notification to the configured ntfy topic."""
        if not self._enabled:
            return False

        if notification.kind not in NON_SENSITIVE_KINDS:
            logger.warning("Dropping sensitive notification kind %s for ntfy", notification.kind)
            return False

        if not self._topic_url:
            logger.warning("ntfy notifier is enabled but no topic_url configured")
            return False

        payload = {
            "title": notification.title,
            "body": notification.body,
        }

        try:
            with httpx.Client(transport=self._transport, timeout=5.0) as client:
                resp = client.post(self._topic_url, json=payload)
                if not resp.is_success:
                    logger.warning("ntfy HTTP post returned non-2xx status: %d", resp.status_code)
                    return False
                return True
        except Exception as exc:
            logger.exception("ntfy HTTP request failed: %s", exc)
            return False
