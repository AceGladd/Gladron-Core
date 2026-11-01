"""Inception interview forks, fact extraction, decision resolution, and persistence."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from typing import Final, Literal, Self

from pydantic import model_validator
from sqlalchemy.orm import Session

from app.core.enums import AutonomyMode
from app.core.errors import NotFoundError, ValidationFailure
from app.core.types import FrozenModel
from app.db.models_core import Project
from app.llm.inception_stack import StackAssessment

MANDATORY_ASK: Final[tuple[str, ...]] = (
    "license_conflict",
    "unsafe_vulnerability_dead_end",
    "destructive_action",
    "contract_change",
    "weakens_gate",
)

_RE_ASYNC: Final[re.Pattern[str]] = re.compile(r"async|asyncio", re.IGNORECASE)
_RE_THREADS: Final[re.Pattern[str]] = re.compile(r"thread", re.IGNORECASE)
_RE_PERSISTENCE: Final[re.Pattern[str]] = re.compile(
    r"database|sqlite|store|persist|session logs", re.IGNORECASE
)
_RE_PACKAGING: Final[re.Pattern[str]] = re.compile(
    r"\bexe\b|installer|package|pyinstaller|nuitka|electron|tauri", re.IGNORECASE
)
_RE_DESKTOP: Final[re.Pattern[str]] = re.compile(r"windows|desktop", re.IGNORECASE)
_RE_IO: Final[re.Pattern[str]] = re.compile(r"i/o|\bio\b|pipeline|stream|queue", re.IGNORECASE)


class Option(FrozenModel):
    """A distinct option available for selection within an architectural fork."""

    id: str
    label: str
    tradeoffs: str
    recommended: bool = False


class Fork(FrozenModel):
    """An architectural interview question presenting multiple mutually exclusive options."""

    id: str
    question: str
    options: list[Option]
    blocking: bool
    reason_mandatory: str | None = None

    @model_validator(mode="after")
    def _validate_options(self) -> Self:
        if not (2 <= len(self.options) <= 4):
            raise ValueError(
                f"Fork {self.id!r} must have between 2 and 4 options, got {len(self.options)}"
            )
        rec_count = sum(1 for o in self.options if o.recommended)
        if rec_count != 1:
            raise ValueError(
                f"Fork {self.id!r} must have exactly one recommended option, got {rec_count}"
            )
        return self


class Answer(FrozenModel):
    """User or automated resolution for a specific architectural fork."""

    fork_id: str
    option_id: str
    answered_by: Literal["user", "auto"]
    note: str = ""


class SpecFacts(FrozenModel):
    """Deterministic architectural characteristics extracted from project specifications."""

    mentions_async: bool
    mentions_threads: bool
    stores_user_data: bool
    mentions_packaging: bool
    desktop_app: bool
    io_heavy: bool


class InterviewStatus(FrozenModel):
    """Current progression state of the inception interview process."""

    state: Literal["needs_decision", "ready"]
    pending: tuple[Fork, ...]
    decisions: tuple[Answer, ...]


def spec_facts_from(spec: str) -> SpecFacts:
    """Extract deterministic architectural indicators from specification text."""
    return SpecFacts(
        mentions_async=bool(_RE_ASYNC.search(spec)),
        mentions_threads=bool(_RE_THREADS.search(spec)),
        stores_user_data=bool(_RE_PERSISTENCE.search(spec)),
        mentions_packaging=bool(_RE_PACKAGING.search(spec)),
        desktop_app=bool(_RE_DESKTOP.search(spec)),
        io_heavy=bool(_RE_IO.search(spec)),
    )


def derive_forks(
    *,
    assessments: Sequence[StackAssessment],
    spec_facts: SpecFacts,
    max_forks: int = 4,
) -> list[Fork]:
    """Derive prioritized architectural decision forks based on stack findings and spec facts."""
    candidates: list[Fork] = []

    # Priority 1: replace_<name> forks for assessments recommended for replacement
    for a in assessments:
        if a.recommendation == "replace":
            slug = re.sub(r"[^a-z0-9]+", "-", a.name.lower()).strip("-")
            fork_id = f"replace-{slug}"

            alt_name = a.alternatives[0] if a.alternatives else "verified alternative"
            alt_label = f"Use verified alternative ({alt_name})"
            alt_tradeoffs = (
                f"Replace {a.name} with verified alternative {alt_name}."
                if a.alternatives
                else "Replace with a verified alternative."
            )

            options = [
                Option(
                    id="keep",
                    label=f"Keep {a.name} as specified",
                    tradeoffs="Retain original dependency despite verified risks or compatibility warnings.",
                    recommended=False,
                ),
                Option(
                    id="alternative",
                    label=alt_label,
                    tradeoffs=alt_tradeoffs,
                    recommended=True,
                ),
                Option(
                    id="lightest_local",
                    label="Pick the lightest local option",
                    tradeoffs="Use the most minimal in-process or lightweight local mechanism.",
                    recommended=False,
                ),
            ]
            candidates.append(
                Fork(
                    id=fork_id,
                    question=f"Replace dependency {a.name} with safer alternative",
                    options=options,
                    blocking=True,
                    reason_mandatory=None,
                )
            )

    # Priority 2: packaging fork
    if spec_facts.mentions_packaging or spec_facts.desktop_app:
        candidates.append(
            Fork(
                id="packaging",
                question="Select target packaging and distribution format",
                options=[
                    Option(
                        id="webview",
                        label="System webview shell",
                        tradeoffs=(
                            "Small distribution size relying on OS webview with OS-managed runtime updates."
                        ),
                        recommended=True,
                    ),
                    Option(
                        id="bundled_chromium",
                        label="Bundled Chromium",
                        tradeoffs=(
                            "Consistent rendering across platforms with larger download footprint "
                            "and bundled engine updates."
                        ),
                        recommended=False,
                    ),
                    Option(
                        id="pyinstaller",
                        label="PyInstaller one-folder",
                        tradeoffs=(
                            "Standalone directory bundle with embedded runtime and filesystem size overhead."
                        ),
                        recommended=False,
                    ),
                    Option(
                        id="nuitka",
                        label="Nuitka compiled binary",
                        tradeoffs="Compiled C binary distribution with longer build times.",
                        recommended=False,
                    ),
                ],
                blocking=False,
                reason_mandatory=None,
            )
        )

    # Priority 3: persistence fork
    if spec_facts.stores_user_data:
        candidates.append(
            Fork(
                id="persistence",
                question="Select data storage and persistence mechanism",
                options=[
                    Option(
                        id="sqlite_wal",
                        label="SQLite WAL unencrypted",
                        tradeoffs=(
                            "Fast embedded storage with concurrent read support; "
                            "measure before deciding if encryption overhead is needed."
                        ),
                        recommended=True,
                    ),
                    Option(
                        id="sqlite_encrypted",
                        label="SQLite with application-level encryption of sensitive columns",
                        tradeoffs=(
                            "Secures private fields at rest with column-level encryption; "
                            "measure before deciding based on cryptographic overhead."
                        ),
                        recommended=False,
                    ),
                    Option(
                        id="external_db",
                        label="External database service",
                        tradeoffs=(
                            "Dedicated database server requiring separate hosting "
                            "and network connection management."
                        ),
                        recommended=False,
                    ),
                ],
                blocking=False,
                reason_mandatory=None,
            )
        )

    # Priority 4: concurrency fork
    if spec_facts.mentions_async or spec_facts.mentions_threads or spec_facts.io_heavy:
        async_rec = spec_facts.io_heavy or spec_facts.mentions_async or not spec_facts.mentions_threads
        candidates.append(
            Fork(
                id="concurrency",
                question="Select primary concurrency model",
                options=[
                    Option(
                        id="asyncio",
                        label="Asyncio event loop",
                        tradeoffs=(
                            "Cooperative multitasking with non-blocking event loop "
                            "for input and output operations."
                        ),
                        recommended=async_rec,
                    ),
                    Option(
                        id="threads",
                        label="Thread pool executor",
                        tradeoffs=(
                            "Operating system threads suitable for blocking calls "
                            "and disk operations subject to Python GIL constraints."
                        ),
                        recommended=not async_rec,
                    ),
                    Option(
                        id="processes",
                        label="Process pool executor",
                        tradeoffs=(
                            "Bypasses Python GIL for compute tasks across separate worker processes "
                            "with IPC serialization overhead."
                        ),
                        recommended=False,
                    ),
                ],
                blocking=False,
                reason_mandatory=None,
            )
        )

    # Priority 5: autonomy fork (always last)
    candidates.append(
        Fork(
            id="autonomy",
            question="Select project autonomy mode",
            options=[
                Option(
                    id="strict_architect",
                    label="Strict Architect",
                    tradeoffs=(
                        "Strict verification boundaries requiring human sign-off on architectural departures."
                    ),
                    recommended=False,
                ),
                Option(
                    id="collaborative_partner",
                    label="Collaborative Partner",
                    tradeoffs=(
                        "Pragmatic collaboration with automated non-blocking defaults "
                        "and human approval on blocking choices."
                    ),
                    recommended=True,
                ),
                Option(
                    id="silent_autopilot",
                    label="Silent Autopilot",
                    tradeoffs=(
                        "Autonomous end-to-end task progression with minimal human intervention "
                        "except mandatory policy gates."
                    ),
                    recommended=False,
                ),
            ],
            blocking=False,
            reason_mandatory=None,
        )
    )

    return candidates[:max_forks]


def mandatory_forks(reasons: Sequence[str]) -> list[Fork]:
    """Create mandatory decision forks for critical policy violations or safety conditions."""
    forks: list[Fork] = []
    seen: set[str] = set()
    for r in reasons:
        if r in MANDATORY_ASK and r not in seen:
            seen.add(r)
            slug = r.replace("_", "-")
            forks.append(
                Fork(
                    id=f"mandatory-{slug}",
                    question=f"Mandatory decision required: {r.replace('_', ' ')}",
                    options=[
                        Option(
                            id="accept_with_note",
                            label="Accept with documented note",
                            tradeoffs="Proceed with documented exception recorded in project decisions.",
                            recommended=False,
                        ),
                        Option(
                            id="choose_alternative",
                            label="Choose safe alternative",
                            tradeoffs="Select compliant alternative resolving risk without policy deviation.",
                            recommended=True,
                        ),
                        Option(
                            id="abort",
                            label="Abort workflow",
                            tradeoffs="Halt orchestration to prevent policy violations or unapproved state.",
                            recommended=False,
                        ),
                    ],
                    blocking=True,
                    reason_mandatory=r,
                )
            )
    return forks


def resolve_forks(
    forks: Sequence[Fork],
    answers: Sequence[Answer],
    mode: AutonomyMode,
) -> InterviewStatus:
    """Resolve interview questions against submitted answers and project autonomy mode."""
    target_mode = AutonomyMode(mode)
    forks_by_id = {f.id: f for f in forks}

    # Validate answers reference existing forks and valid options
    answered_map: dict[str, Answer] = {}
    for a in answers:
        fork = forks_by_id.get(a.fork_id)
        if fork is None:
            raise ValidationFailure(f"Answer references unknown fork {a.fork_id!r}")
        valid_opts = {o.id for o in fork.options}
        if a.option_id not in valid_opts:
            valid_sorted = sorted(valid_opts)
            raise ValidationFailure(
                f"Invalid option {a.option_id!r} for fork {a.fork_id!r}; valid options are {valid_sorted}"
            )

        if a.fork_id in answered_map:
            existing = answered_map[a.fork_id]
            if existing.answered_by == "user" and a.answered_by == "auto":
                continue
        answered_map[a.fork_id] = a

    pending: list[Fork] = []
    decisions: list[Answer] = []

    for fork in forks:
        if fork.id in answered_map:
            decisions.append(answered_map[fork.id])
            continue

        # Unanswered fork
        if fork.reason_mandatory is not None:
            pending.append(fork)
            continue

        rec_opt = next(o for o in fork.options if o.recommended)

        if target_mode == AutonomyMode.STRICT_ARCHITECT:
            if fork.id == "autonomy":
                pending.append(fork)
            else:
                decisions.append(
                    Answer(
                        fork_id=fork.id,
                        option_id=rec_opt.id,
                        answered_by="auto",
                        note="strict architect default",
                    )
                )
        elif target_mode == AutonomyMode.COLLABORATIVE_PARTNER:
            if fork.blocking:
                pending.append(fork)
            else:
                decisions.append(
                    Answer(
                        fork_id=fork.id,
                        option_id=rec_opt.id,
                        answered_by="auto",
                        note="collaborative partner default",
                    )
                )
        elif target_mode == AutonomyMode.SILENT_AUTOPILOT:
            decisions.append(
                Answer(
                    fork_id=fork.id,
                    option_id=rec_opt.id,
                    answered_by="auto",
                    note="silent autopilot default",
                )
            )

    state: Literal["needs_decision", "ready"] = "ready" if len(pending) == 0 else "needs_decision"
    return InterviewStatus(
        state=state,
        pending=tuple(pending),
        decisions=tuple(decisions),
    )


class DecisionStore:
    """Store and retrieve inception interview state within Project.settings_json."""

    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def save_forks(self, project_id: str, forks: Sequence[Fork]) -> None:
        """Persist generated interview forks into the project settings document."""
        with self._session_factory() as session:
            proj = session.get(Project, project_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {project_id!r} not found",
                    details={"project_id": project_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            inception = (
                dict(s_json.get("inception", {}))
                if isinstance(s_json.get("inception"), dict)
                else {}
            )
            inception["forks"] = [f.model_dump(mode="json") for f in forks]
            s_json["inception"] = inception
            proj.settings_json = s_json
            session.commit()

    def load_forks(self, project_id: str) -> list[Fork]:
        """Load stored interview forks from the project settings document."""
        with self._session_factory() as session:
            proj = session.get(Project, project_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {project_id!r} not found",
                    details={"project_id": project_id},
                )
            s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
            inception = s_json.get("inception", {}) if isinstance(s_json, dict) else {}
            raw = inception.get("forks", []) if isinstance(inception, dict) else []
            return [Fork.model_validate(f) for f in raw]

    def save_answers(self, project_id: str, answers: Sequence[Answer]) -> None:
        """Merge and persist interview answers, ensuring user answers override auto answers."""
        with self._session_factory() as session:
            proj = session.get(Project, project_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {project_id!r} not found",
                    details={"project_id": project_id},
                )
            s_json = dict(proj.settings_json) if isinstance(proj.settings_json, dict) else {}
            inception = (
                dict(s_json.get("inception", {}))
                if isinstance(s_json.get("inception"), dict)
                else {}
            )
            raw = inception.get("answers", []) if isinstance(inception, dict) else []

            merged: dict[str, Answer] = {}
            for item in raw:
                ans = Answer.model_validate(item)
                merged[ans.fork_id] = ans

            for ans in answers:
                if ans.fork_id in merged:
                    existing = merged[ans.fork_id]
                    if existing.answered_by == "user" and ans.answered_by == "auto":
                        continue
                merged[ans.fork_id] = ans

            inception["answers"] = [a.model_dump(mode="json") for a in merged.values()]
            s_json["inception"] = inception
            proj.settings_json = s_json
            session.commit()

    def load_answers(self, project_id: str) -> list[Answer]:
        """Load stored interview answers from the project settings document."""
        with self._session_factory() as session:
            proj = session.get(Project, project_id)
            if proj is None:
                raise NotFoundError(
                    f"Project {project_id!r} not found",
                    details={"project_id": project_id},
                )
            s_json = proj.settings_json if isinstance(proj.settings_json, dict) else {}
            inception = s_json.get("inception", {}) if isinstance(s_json, dict) else {}
            raw = inception.get("answers", []) if isinstance(inception, dict) else []
            return [Answer.model_validate(a) for a in raw]
