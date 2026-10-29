"""Logging configuration with secret redaction and JSON output (master spec section 6.3)."""

from __future__ import annotations

import copy
import json
import logging
import sys
from datetime import UTC, datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Final

from app.core.errors import ConfigError
from app.core.ids import to_iso_z
from app.core.redactor import Redactor, get_redactor

HANDLER_TAG: Final[str] = "gladron"
_TAG_ATTR: Final[str] = "gladron_tag"

STANDARD_LOGRECORD_ATTRS: Final[frozenset[str]] = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)


class RedactingJsonFormatter(logging.Formatter):
    """JSON formatter that redacts registered secrets and pattern matches."""

    def __init__(self, redactor: Redactor) -> None:
        super().__init__()
        self._redactor = redactor

    @property
    def redactor(self) -> Redactor:
        return self._redactor

    def format(self, record: logging.LogRecord) -> str:
        """Format record as a single-line JSON string without mutating caller's record."""
        rec_copy = copy.copy(record)

        extra: dict[str, object] = {}
        for k, v in rec_copy.__dict__.items():
            if k not in STANDARD_LOGRECORD_ATTRS:
                extra[k] = self._redactor.redact_obj(v)

        dt = datetime.fromtimestamp(rec_copy.created, tz=UTC)
        formatted_msg = rec_copy.getMessage()
        redacted_msg = self._redactor.redact(formatted_msg)

        doc: dict[str, object] = {
            "ts": to_iso_z(dt),
            "level": rec_copy.levelname,
            "logger": rec_copy.name,
            "message": redacted_msg,
            "extra": extra,
        }

        if rec_copy.exc_info:
            formatted_exc = self.formatException(rec_copy.exc_info)
            doc["exc"] = self._redactor.redact(formatted_exc)

        return json.dumps(doc, ensure_ascii=False, default=str)


def configure_logging(
    logs_dir: Path,
    *,
    level: str = "INFO",
    redactor: Redactor | None = None,
    console: bool = True,
) -> None:
    """Configure root logger with rotating file and optional console handlers."""
    level_upper = level.upper()
    level_int = logging.getLevelName(level_upper)
    if not isinstance(level_int, int):
        raise ConfigError(f"invalid log level: {level}")

    logs_dir.mkdir(parents=True, exist_ok=True)
    active_redactor = redactor if redactor is not None else get_redactor()

    root = logging.getLogger()

    # Remove and close only existing gladron handlers
    for h in list(root.handlers):
        if getattr(h, _TAG_ATTR, None) == HANDLER_TAG:
            root.removeHandler(h)
            h.close()

    formatter = RedactingJsonFormatter(active_redactor)

    file_handler = RotatingFileHandler(
        logs_dir / "gladron.log",
        maxBytes=5_000_000,
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setFormatter(formatter)
    setattr(file_handler, _TAG_ATTR, HANDLER_TAG)
    root.addHandler(file_handler)

    if console:
        console_handler = logging.StreamHandler(sys.stderr)
        console_handler.setFormatter(formatter)
        setattr(console_handler, _TAG_ATTR, HANDLER_TAG)
        root.addHandler(console_handler)

    root.setLevel(level_int)


def get_logger(name: str) -> logging.Logger:
    """Return a logger namespaced under gladron."""
    return logging.getLogger(f"gladron.{name}")
