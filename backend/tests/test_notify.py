"""Tests for the notification subsystem (toasts, ntfy, rate limiting, and composition)."""

from __future__ import annotations

import json
import logging
from typing import Final

import httpx
import pytest

from app.core.errors import ValidationFailure
from app.notify.base import (
    TEXTS,
    CompositeNotifier,
    Notification,
    Notifier,
    RateLimitedNotifier,
    build_notification,
)
from app.notify.toast import (
    NtfyNotifier,
    WindowsToastNotifier,
)


class MockNotifier(Notifier):
    """Fake notifier collecting notifications for deterministic testing."""

    def __init__(self, *, succeed: bool = True, should_raise: bool = False) -> None:
        self.succeed = succeed
        self.should_raise = should_raise
        self.received: list[Notification] = []
        self.call_count: int = 0

    def notify(self, notification: Notification) -> bool:
        self.call_count += 1
        if self.should_raise:
            raise RuntimeError("MockNotifier exploded")
        if self.succeed:
            self.received.append(notification)
            return True
        return False


class FakeToaster:
    """Fake Windows toaster collecting shown toasts."""

    def __init__(self, *, should_raise: bool = False) -> None:
        self.shown: list[object] = []
        self.should_raise = should_raise

    def show_toast(self, toast: object) -> None:
        if self.should_raise:
            raise RuntimeError("WinRT API call failed")
        self.shown.append(toast)


class FakeActivatedArgs:
    """Fake WinRT toast activated event args."""

    def __init__(self, arguments: str | None = None) -> None:
        self.arguments = arguments


def test_exact_texts_all_six_kinds() -> None:
    """Exact templates for all six notification kinds with sample fields."""
    # 1. module_passed
    n1 = build_notification("module_passed", "proj1", n=1, title="auth")
    assert n1.body == "✅ Gladron: Module 1 (auth) passed all checks — ready for your command."
    assert n1.title == "auth"
    assert n1.module_order == 1

    # 2. halted
    n2 = build_notification("halted", "proj1", n=2, attempts=5)
    assert n2.body == "🛑 Gladron: Module 2 failed 5/5 attempts — human intervention required."
    assert n2.title == "Gladron"
    assert n2.module_order == 2

    # 3. infra_blocked
    n3 = build_notification("infra_blocked", "proj1", n=3, adapter="agy_headless")
    assert n3.body == "⚠️ Gladron: Module 3 is blocked — the worker is unreachable (agy_headless)."
    assert n3.module_order == 3

    # 4. quota_paused
    n4 = build_notification("quota_paused", "proj1", resume_at="2026-11-02T04:00:00Z")
    assert n4.body == "⏸ Gladron: paused until 2026-11-02T04:00:00Z — provider quota reached."
    assert n4.module_order is None

    # 5. decision_needed
    n5 = build_notification("decision_needed", "proj1", what="migration strategy")
    assert n5.body == "❓ Gladron: your decision is needed (migration strategy)."
    assert n5.module_order is None

    # 6. plan_ready
    n6 = build_notification("plan_ready", "proj1", count=8)
    assert n6.body == "📋 Gladron: the plan is ready for review (8 modules)."
    assert n6.module_order is None

    # Verify TEXTS mapping completeness
    expected_keys: Final[set[str]] = {
        "module_passed",
        "halted",
        "infra_blocked",
        "quota_paused",
        "decision_needed",
        "plan_ready",
    }
    assert set(TEXTS.keys()) == expected_keys


def test_truncation_and_control_character_stripping() -> None:
    """Titles and bodies are capped at 200 chars and control chars are stripped."""
    # Title truncation and control char stripping
    dirty_title = "Title\x00\x1b[31m\r\nClean" + ("X" * 300)
    notif = build_notification("halted", "p1", title=dirty_title, n=1, attempts=1)
    assert "\x00" not in notif.title
    assert "\x1b" not in notif.title
    assert "\r" not in notif.title
    assert "\n" not in notif.title
    assert len(notif.title) == 200
    assert notif.title.startswith("Title[31mCleanXXXX")

    # Body truncation and control char stripping
    dirty_what = "Question\x00\x07\t\n" + ("Y" * 300)
    notif2 = build_notification("decision_needed", "p1", what=dirty_what)
    assert "\x00" not in notif2.body
    assert "\x07" not in notif2.body
    assert "\t" not in notif2.body
    assert "\n" not in notif2.body
    assert len(notif2.body) == 200


def test_module_passed_continue_action_and_halted_urgent() -> None:
    """module_passed carries Continue action; halted is urgent."""
    notif_passed = build_notification("module_passed", "p1", n=1, title="auth")
    assert notif_passed.action_label == "Continue"
    assert notif_passed.action_id == "approve_next"
    assert notif_passed.urgent is False

    notif_halted = build_notification("halted", "p1", n=1, attempts=5)
    assert notif_halted.urgent is True
    assert notif_halted.action_label is None
    assert notif_halted.action_id is None

    # Missing required field raises ValidationFailure
    with pytest.raises(ValidationFailure, match="Missing required field"):
        build_notification("module_passed", "p1", n=1)  # missing title


def test_rate_limiter_window_with_fake_clock() -> None:
    """RateLimitedNotifier drops duplicate notifications within the time window."""
    current_time = [1000.0]

    def fake_clock() -> float:
        return current_time[0]

    inner = MockNotifier()
    limiter = RateLimitedNotifier(inner, window_s=30.0, clock=fake_clock)

    n1 = build_notification("module_passed", "proj_a", n=1, title="mod1")
    n2 = build_notification("module_passed", "proj_a", n=2, title="mod2")

    # First notification goes through
    assert limiter.notify(n1) is True
    assert inner.call_count == 1

    # Immediate duplicate within window is dropped
    current_time[0] = 1010.0  # 10s later (< 30s)
    assert limiter.notify(n1) is False
    assert inner.call_count == 1

    # Different module_order goes through
    assert limiter.notify(n2) is True
    assert inner.call_count == 2

    # After window expires, n1 is allowed again
    current_time[0] = 1030.5  # 30.5s after initial send at 1000.0
    assert limiter.notify(n1) is True
    assert inner.call_count == 3


def test_composite_isolation_of_failures(caplog: pytest.LogCaptureFixture) -> None:
    """CompositeNotifier dispatches to all notifiers despite exceptions or failures."""
    notifier_exploding = MockNotifier(should_raise=True)
    notifier_good = MockNotifier(succeed=True)
    notifier_false = MockNotifier(succeed=False)

    composite = CompositeNotifier([notifier_exploding, notifier_good, notifier_false])
    notif = build_notification("plan_ready", "p1", count=4)

    with caplog.at_level(logging.WARNING):
        result = composite.notify(notif)

    assert result is True
    assert notifier_exploding.call_count == 1
    assert notifier_good.call_count == 1
    assert len(notifier_good.received) == 1
    assert notifier_false.call_count == 1

    # Verify error was logged and did not stop remaining notifiers
    assert any("raised exception" in record.message for record in caplog.records)
    assert any("returned False" in record.message for record in caplog.records)


def test_toast_notifier_with_fake_toaster(caplog: pytest.LogCaptureFixture) -> None:
    """WindowsToastNotifier sends to toaster, handles action callback, and isolates errors."""
    fake_toaster = FakeToaster()
    action_log: list[tuple[str, str]] = []

    def on_action(action_id: str, project_id: str) -> None:
        action_log.append((action_id, project_id))

    notifier = WindowsToastNotifier(
        app_name="GladronTest",
        on_action=on_action,
        toaster_factory=lambda name: fake_toaster,
    )

    notif = build_notification("module_passed", "project_xyz", n=1, title="api")
    assert notifier.notify(notif) is True
    assert len(fake_toaster.shown) == 1

    toast_obj = fake_toaster.shown[0]
    assert hasattr(toast_obj, "on_activated")
    callback = getattr(toast_obj, "on_activated")  # noqa: B009
    assert callable(callback)

    # 1. Activation callback invoked with arguments
    callback(FakeActivatedArgs(arguments="approve_next"))
    assert action_log == [("approve_next", "project_xyz")]

    # 2. Callback exception is swallowed and logged
    action_log.clear()

    def exploding_action(action_id: str, project_id: str) -> None:
        raise RuntimeError("Callback explosion")

    notifier_exploding = WindowsToastNotifier(
        app_name="GladronTest",
        on_action=exploding_action,
        toaster_factory=lambda name: fake_toaster,
    )
    assert notifier_exploding.notify(notif) is True
    toast_obj2 = fake_toaster.shown[1]
    callback2 = getattr(toast_obj2, "on_activated")  # noqa: B009

    with caplog.at_level(logging.ERROR):
        # Must not raise
        callback2(FakeActivatedArgs(arguments="approve_next"))
    assert any("Toast activation callback error" in record.message for record in caplog.records)

    # 3. Toaster exception causes notify to return False
    broken_toaster = FakeToaster(should_raise=True)
    notifier_broken = WindowsToastNotifier(
        app_name="GladronTest",
        on_action=on_action,
        toaster_factory=lambda name: broken_toaster,
    )
    assert notifier_broken.notify(notif) is False


def test_ntfy_disabled_no_request() -> None:
    """Disabled ntfy notifier makes zero network requests."""
    sent_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_requests.append(request)
        return httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(handler)
    notifier = NtfyNotifier(
        enabled=False,
        topic_url="https://ntfy.sh/gladron-topic",
        transport=transport,
    )

    notif = build_notification("plan_ready", "p1", count=3)
    assert notifier.notify(notif) is False
    assert len(sent_requests) == 0


def test_ntfy_enabled_request_body_https_and_status() -> None:
    """Enabled ntfy validates https, sends only title/body, and handles non-2xx."""
    # HTTPS validation in topic_url
    with pytest.raises(ValidationFailure, match="must use https"):
        NtfyNotifier(topic_url="http://ntfy.sh/insecure-topic")

    with pytest.raises(ValidationFailure, match="topic_url is required"):
        NtfyNotifier(enabled=True, topic_url=None)

    with pytest.raises(ValidationFailure, match="missing topic name"):
        NtfyNotifier(topic_url="https://ntfy.sh/")

    sent_requests: list[httpx.Request] = []
    status_response = [200]

    def handler(request: httpx.Request) -> httpx.Response:
        sent_requests.append(request)
        return httpx.Response(status_response[0], json={"status": "ok"})

    transport = httpx.MockTransport(handler)
    notifier = NtfyNotifier(
        enabled=True,
        topic_url="https://ntfy.sh/gladron-alert-channel",
        transport=transport,
    )

    notif = build_notification(
        "module_passed",
        "secret_project_42",
        n=1,
        title="auth_service",
    )

    # Success delivery
    assert notifier.notify(notif) is True
    assert len(sent_requests) == 1

    req = sent_requests[0]
    assert req.method == "POST"
    assert str(req.url) == "https://ntfy.sh/gladron-alert-channel"

    # Request body contains ONLY title and body
    raw_json = req.content.decode("utf-8")
    payload = json.loads(raw_json)
    assert set(payload.keys()) == {"title", "body"}
    assert payload["title"] == "auth_service"
    expected_body = "✅ Gladron: Module 1 (auth_service) passed all checks — ready for your command."
    assert payload["body"] == expected_body

    # Assert absence of project id, paths, or prompts
    assert "secret_project_42" not in raw_json
    assert "project" not in payload
    assert "path" not in payload

    # Non-2xx response status -> returns False
    status_response[0] = 500
    assert notifier.notify(notif) is False


def test_ntfy_never_makes_request_for_halted_details() -> None:
    """Ntfy never requests or leaks forensic/halted findings beyond the templated text."""
    sent_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent_requests.append(request)
        return httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(handler)
    notifier = NtfyNotifier(
        enabled=True,
        topic_url="https://ntfy.sh/gladron-topic",
        transport=transport,
    )

    notif = build_notification("halted", "sensitive_project_99", n=4, attempts=5)
    assert notifier.notify(notif) is True

    # Exactly one request sent
    assert len(sent_requests) == 1
    req = sent_requests[0]
    payload = json.loads(req.content.decode("utf-8"))

    assert set(payload.keys()) == {"title", "body"}
    assert payload["body"] == "🛑 Gladron: Module 4 failed 5/5 attempts — human intervention required."

    raw_text = req.content.decode("utf-8").lower()
    assert "sensitive_project_99" not in raw_text
    assert "triage" not in raw_text
    assert "forensic" not in raw_text
    assert "findings" not in raw_text
    assert "prompts" not in raw_text
