"""Tests for pattern and secret redactor."""

from __future__ import annotations

import concurrent.futures
from pathlib import Path

import pytest

from app.core.config import (
    Settings,
    default_data_dir,
    ensure_data_dirs,
    load_policy,
    load_settings,
    render_settings_toml,
    write_default_settings,
)
from app.core.redactor import (
    REDACTED,
    PatternHit,
    Redactor,
    get_redactor,
    high_entropy_tokens,
    shannon_entropy,
)


@pytest.mark.parametrize(
    ("pattern_name", "prefix", "suffix"),
    [
        ("aws_access_key", "AK" + "IA", "1234567890ABCDEF"),
        ("google_api_key", "AI" + "za" + "Sy", "D1234567890abcdefghijklmnopqrstuv"),
        ("openai_style_key", "sk" + "-", "proj_1234567890abcdefghijklmnopqr"),
        ("github_token", "gh" + "p_", "1234567890abcdefghijklmnopqrstuvwxyz12"),
        ("slack_token", "xox" + "b-", "1234567890-abcdefghij"),
        (
            "jwt",
            "ey" + "JhYmNkZWZnaGlqa2xt.",
            "ZXlKaGJtTmxjblJwYjI0.ZXlKaGJtTmxjblJwYjI0",
        ),
        ("private_key_block", "-----" + "BEGIN RSA ", "PRIVATE KEY" + "-----"),
        ("bearer_token", "Bearer ", "1234567890abcdefghijklmnopqrstuvwxyz"),
        ("assignment_secret", "api_key" + " = ", "1234567890abcdef123456"),
    ],
)
def test_patterns_redaction(pattern_name: str, prefix: str, suffix: str) -> None:
    redactor = Redactor()
    fake_token = prefix + suffix
    text = f"prefix {fake_token} suffix"
    redacted = redactor.redact(text)
    assert REDACTED in redacted
    assert fake_token not in redacted
    assert redacted == f"prefix {REDACTED} suffix"

    hits = redactor.find_patterns(text)
    assert len(hits) == 1
    assert hits[0].name == pattern_name


def test_registered_secret_replaced_everywhere_including_twice() -> None:
    redactor = Redactor()
    secret = "my_custom_secret_phrase_123"
    redactor.register(secret)
    text = f"start {secret} middle {secret} end"
    assert redactor.redact(text) == f"start {REDACTED} middle {REDACTED} end"


def test_longest_first_redaction() -> None:
    redactor = Redactor()
    short_sec = "abcdefgh12"
    long_sec = "abcdefgh1234567"
    redactor.register(short_sec)
    redactor.register(long_sec)
    text = f"payload with {long_sec} value"
    assert redactor.redact(text) == f"payload with {REDACTED} value"


def test_register_short_secret_raises_value_error() -> None:
    redactor = Redactor()
    with pytest.raises(ValueError, match="at least 8 characters"):
        redactor.register("short")


def test_unregister_removes_secret_and_ignores_missing() -> None:
    redactor = Redactor()
    secret = "secret_to_remove_123"
    redactor.register(secret)
    assert redactor.redact(f"val {secret}") == f"val {REDACTED}"
    redactor.unregister(secret)
    assert redactor.redact(f"val {secret}") == f"val {secret}"
    redactor.unregister("non_existent_secret")


def test_redact_obj_nested_structures_and_immutability() -> None:
    redactor = Redactor()
    secret = "top_secret_token_value_77"
    redactor.register(secret)

    original: dict[str, object] = {
        "text": f"contains {secret}",
        "nested_list": [10, f"list {secret}", False],
        "nested_tuple": (f"tuple {secret}", 20),
        "nested_dict": {"inner": f"inner {secret}"},
        "number": 42,
    }

    original_copy: dict[str, object] = {
        "text": f"contains {secret}",
        "nested_list": [10, f"list {secret}", False],
        "nested_tuple": (f"tuple {secret}", 20),
        "nested_dict": {"inner": f"inner {secret}"},
        "number": 42,
    }

    result = redactor.redact_obj(original)

    # Verify original input is unchanged
    assert original == original_copy

    expected = {
        "text": f"contains {REDACTED}",
        "nested_list": [10, f"list {REDACTED}", False],
        "nested_tuple": (f"tuple {REDACTED}", 20),
        "nested_dict": {"inner": f"inner {REDACTED}"},
        "number": 42,
    }
    assert result == expected
    assert isinstance(result, dict)
    assert isinstance(result["nested_tuple"], tuple)


def test_find_patterns_ordering_and_names() -> None:
    redactor = Redactor()
    aws_token = "AK" + "IA" + "1234567890ABCDEF"
    gh_token = "gh" + "p_" + "1234567890abcdefghijklmnopqrstuvwxyz12"
    text = f"AWS: {aws_token} then GitHub: {gh_token}"

    hits = redactor.find_patterns(text)
    assert len(hits) == 2
    assert hits[0].name == "aws_access_key"
    assert hits[1].name == "github_token"
    assert hits[0].start < hits[1].start
    assert text[hits[0].start : hits[0].end] == aws_token
    assert text[hits[1].start : hits[1].end] == gh_token
    assert isinstance(hits[0], PatternHit)


def test_shannon_entropy() -> None:
    assert shannon_entropy("") == 0.0
    assert shannon_entropy("aaaa") == 0.0
    # 32 characters with diverse alphabet
    high_var_32 = "aB3$kL9#mP1!xZ8&qW4*vR7@jT2^yN6%"[:32]
    assert shannon_entropy(high_var_32) > 4.0


def test_high_entropy_tokens() -> None:
    token_40 = "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1eF3hJ5kL7n"
    sentence = "This is a regular English sentence that contains normal words and punctuation."
    low_variety = "0000000000000000000000000000"
    disallowed_token = "aB3dE5gH7jK9mN1pQ3sT5vW7yZ9bC1!@#$"

    combined = (
        f'{sentence} Config: key="{token_40}"; dummy={low_variety} '
        f'and repeat="{token_40}" invalid="{disallowed_token}"'
    )
    tokens = high_entropy_tokens(combined)

    assert token_40 in tokens
    assert len([t for t in tokens if t == token_40]) == 1  # returned once
    assert low_variety not in tokens
    assert disallowed_token not in tokens
    assert not any("sentence" in t for t in tokens)


def test_get_redactor_singleton_identity() -> None:
    redactor1 = get_redactor()
    redactor2 = get_redactor()
    assert redactor1 is redactor2


def test_thread_safety_smoke_test() -> None:
    redactor = Redactor()

    def _worker(thread_idx: int) -> None:
        for i in range(200):
            secret = f"thread_secret_{thread_idx}_{i:04d}"
            redactor.register(secret)
            text = f"payload contains {secret} in thread {thread_idx}"
            redacted = redactor.redact(text)
            assert REDACTED in redacted
            assert secret not in redacted
            redactor.unregister(secret)

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as executor:
        futures = [executor.submit(_worker, idx) for idx in range(8)]
        for fut in concurrent.futures.as_completed(futures):
            fut.result()


def test_redact_with_settings_and_policy_integration(tmp_path: Path) -> None:
    redactor = Redactor()
    secret = "secret_integration_val_123"
    redactor.register(secret)

    settings = Settings()
    dumped = settings.model_dump()
    dumped["custom_secret"] = secret
    redacted = redactor.redact_obj(dumped)
    assert isinstance(redacted, dict)
    assert redacted["custom_secret"] == REDACTED

    rendered = render_settings_toml(settings)
    assert redactor.redact(rendered + secret) == rendered + REDACTED

    dirs = ensure_data_dirs(tmp_path / "cfg")
    assert default_data_dir() is not None
    assert write_default_settings(dirs.settings_path) is True
    assert load_settings(tmp_path / "cfg") == settings

    repo_policy = Path(__file__).resolve().parents[2] / "policy.toml"
    policy = load_policy(repo_policy)
    pol_dumped = policy.model_dump()
    pol_dumped["token"] = secret
    redacted_policy = redactor.redact_obj(pol_dumped)
    assert isinstance(redacted_policy, dict)
    assert redacted_policy["token"] == REDACTED

