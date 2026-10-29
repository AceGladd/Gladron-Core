"""Unit tests for errors and cross-module types."""

from __future__ import annotations

import re

import pytest
from pydantic import ValidationError

from app.core.enums import GateId, Severity
from app.core.errors import (
    AuthError,
    ExecError,
    ExecTimeoutError,
    GladronError,
    PathEscapeError,
    SecretNotFoundError,
    SecurityError,
    VaultUnavailableError,
)
from app.core.types import (
    Finding,
    Handoff,
    ProbeResult,
    Section,
    make_fingerprint,
)


def _get_subclasses_recursive(cls: type[GladronError]) -> set[type[GladronError]]:
    subclasses: set[type[GladronError]] = set()
    for sub in cls.__subclasses__():
        subclasses.add(sub)
        subclasses.update(_get_subclasses_recursive(sub))
    return subclasses


def test_error_subclasses_hierarchy_and_unique_codes() -> None:
    # 1. Every GladronError subclass defined in errors.py has a unique, non-empty code,
    # and isinstance relationships hold.
    all_subclasses = _get_subclasses_recursive(GladronError)
    assert len(all_subclasses) >= 13

    codes: set[str] = set()
    for sub in all_subclasses:
        assert isinstance(sub.code, str)
        assert len(sub.code) > 0
        assert sub.code not in codes
        codes.add(sub.code)

    # Specific inheritance hierarchies
    assert issubclass(VaultUnavailableError, SecurityError)
    assert issubclass(SecretNotFoundError, SecurityError)
    assert issubclass(PathEscapeError, SecurityError)
    assert issubclass(AuthError, SecurityError)
    assert issubclass(ExecTimeoutError, ExecError)

    # Instance-level verification
    assert isinstance(VaultUnavailableError("msg"), SecurityError)
    assert isinstance(SecretNotFoundError("msg"), SecurityError)
    assert isinstance(PathEscapeError("msg"), SecurityError)
    assert isinstance(AuthError("msg"), SecurityError)
    assert isinstance(ExecTimeoutError("msg"), ExecError)


def test_gladron_error_message_and_details_immutability() -> None:
    # 2. GladronError("m", details={"a": 1}) exposes .message == "m" and .details == {"a": 1};
    # default details is {}; mutating the passed mapping afterwards does not change .details.
    err = GladronError("m", details={"a": 1})
    assert err.message == "m"
    assert err.details == {"a": 1}

    default_err = GladronError("default")
    assert default_err.details == {}

    original_map = {"k": "v", "num": 100}
    mut_err = GladronError("mut", details=original_map)
    original_map["k"] = "changed"
    original_map["new"] = "added"
    assert mut_err.details == {"k": "v", "num": 100}


def test_make_fingerprint_stability_and_normalization() -> None:
    # 3. make_fingerprint is stable: same inputs give the same 16-hex value;
    # digits in messages are collapsed ("line 12 failed" equals "line 99 failed");
    # Windows and POSIX path spellings of the same file give the same value;
    # different rule_id gives a different value.
    fp1 = make_fingerprint(GateId.G1, "R1", "src/file.py", "line 12 failed")
    fp2 = make_fingerprint(GateId.G1, "R1", "src/file.py", "line 12 failed")
    assert fp1 == fp2
    assert len(fp1) == 16
    assert re.match(r"^[0-9a-f]{16}$", fp1) is not None

    # Digits collapsed
    fp_digit1 = make_fingerprint(GateId.G1, "R1", "src/file.py", "line 12 failed")
    fp_digit2 = make_fingerprint(GateId.G1, "R1", "src/file.py", "line 99 failed")
    assert fp_digit1 == fp_digit2

    # Windows vs POSIX path normalization
    fp_posix = make_fingerprint(GateId.G1, "R1", "src/pkg/mod.py", "failed")
    fp_win = make_fingerprint(GateId.G1, "R1", "src\\pkg\\mod.py", "failed")
    assert fp_posix == fp_win

    # Different rule_id produces different fingerprint
    fp_r1 = make_fingerprint(GateId.G1, "RULE_1", "src/file.py", "failed")
    fp_r2 = make_fingerprint(GateId.G1, "RULE_2", "src/file.py", "failed")
    assert fp_r1 != fp_r2


def test_finding_validations_and_immutability() -> None:
    # 4. Finding rejects line=0, rejects extra fields, is frozen (assignment raises ValidationError),
    # and accepts a valid instance built with make_fingerprint.
    fp = make_fingerprint(GateId.G2, "MYPY_STRICT", "app/main.py", "type error")
    valid = Finding(
        gate=GateId.G2,
        severity=Severity.HIGH,
        rule_id="MYPY_STRICT",
        file="app/main.py",
        line=10,
        message="type error",
        evidence="code snippet",
        fingerprint=fp,
    )
    assert valid.line == 10
    assert valid.fingerprint == fp

    # Rejects line=0
    with pytest.raises(ValidationError):
        Finding(
            gate=GateId.G2,
            severity=Severity.HIGH,
            rule_id="MYPY_STRICT",
            message="type error",
            fingerprint=fp,
            line=0,
        )

    # Rejects extra fields
    with pytest.raises(ValidationError):
        Finding(
            gate=GateId.G2,
            severity=Severity.HIGH,
            rule_id="MYPY_STRICT",
            message="type error",
            fingerprint=fp,
            extra_field="disallowed",  # type: ignore[call-arg] # test extra fields forbidden
        )

    # Frozen: assignment raises ValidationError
    with pytest.raises(ValidationError):
        valid.message = "mutated"  # type: ignore[misc] # test frozen model immutability


def test_section_priority_bounds() -> None:
    # 5. Section rejects priority=-1 and priority=101.
    valid_sec = Section(name="sec", priority=50, text="body")
    assert valid_sec.priority == 50

    with pytest.raises(ValidationError):
        Section(name="sec", priority=-1, text="body")

    with pytest.raises(ValidationError):
        Section(name="sec", priority=101, text="body")


def test_handoff_validations() -> None:
    # 6. Handoff accepts a valid payload, rejects status="finished", rejects attempt=0.
    valid_handoff = Handoff(
        module=1,
        attempt=1,
        status="done",
        summary="Module ready",
        files_changed=["a.py"],
        commands_run=["check.ps1"],
    )
    assert valid_handoff.status == "done"
    assert valid_handoff.attempt == 1

    # Rejects status="finished"
    with pytest.raises(ValidationError):
        Handoff(
            module=1,
            attempt=1,
            status="finished",  # type: ignore[arg-type] # test invalid status rejected
            summary="Done",
        )

    # Rejects attempt=0
    with pytest.raises(ValidationError):
        Handoff(
            module=1,
            attempt=0,
            status="done",
            summary="Done",
        )


def test_probe_result_roundtrip_json() -> None:
    # 7. ProbeResult round-trips through model_dump_json() and model_validate_json().
    probe = ProbeResult(name="git", ok=True, detail="git version 2.45", version="2.45.0")
    json_data = probe.model_dump_json()
    reconstructed = ProbeResult.model_validate_json(json_data)
    assert reconstructed == probe
    assert reconstructed.name == "git"
    assert reconstructed.ok is True
    assert reconstructed.detail == "git version 2.45"
    assert reconstructed.version == "2.45.0"
