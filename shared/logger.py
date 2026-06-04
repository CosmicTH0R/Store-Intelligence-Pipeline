"""
shared/logger.py
────────────────
Structured JSON logging factory for the Store Intelligence Pipeline.

Every log line emitted by any service is a single-line JSON object, making
it trivially parseable by log aggregators (Loki, CloudWatch, Datadog, etc.)
and easily human-readable via `docker compose logs | jq`.

Usage
-----
    from shared.logger import get_logger
    log = get_logger(__name__)
    log.info("session_closed", entity_id=42, duration_secs=312.5)

Extra keyword arguments beyond the standard message become top-level keys in
the JSON output, enabling structured querying such as:
    docker compose logs api-gateway | jq 'select(.entity_id == 42)'
"""

from __future__ import annotations

import json
import logging
import sys
import traceback
from datetime import datetime, timezone
from typing import Any

# ──────────────────────────────────────────────────────────────────────────────
# Internal sentinel: tracks whether root logging has been bootstrapped so we
# never call basicConfig() twice in the same process.
# ──────────────────────────────────────────────────────────────────────────────
_LOGGING_INITIALIZED = False

# Fields that belong to LogRecord internals and must never be surfaced as
# extra user-defined keys in the JSON output.
_LOGRECORD_RESERVED_KEYS: frozenset[str] = frozenset({
    "args", "asctime", "created", "exc_info", "exc_text", "filename",
    "funcName", "levelname", "levelno", "lineno", "message", "module",
    "msecs", "msg", "name", "pathname", "process", "processName",
    "relativeCreated", "stack_info", "thread", "threadName",
    "taskName",  # Python 3.12+
})


class _JSONFormatter(logging.Formatter):
    """
    Converts a :class:`logging.LogRecord` into a single-line JSON string.

    The canonical output shape is::

        {
          "timestamp":  "2026-04-10T14:23:11.042Z",   # UTC ISO-8601 with ms
          "level":      "INFO",
          "service":    "cv-pipeline",
          "logger":     "cv_service.video_simulator",
          "event":      "simulation_complete",
          "module":     "video_simulator",
          "line":       183,
          ...                                          # caller-supplied extras
          "exception":  "..."                          # present only on errors
        }
    """

    def __init__(self, service_name: str) -> None:
        super().__init__()
        self.service_name = service_name

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003
        # Resolve the message first (handles %-formatting)
        record.message = record.getMessage()

        # Build the mandatory base object
        log_obj: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%S.%f"
            )[:-3] + "Z",
            "level":   record.levelname,
            "service": self.service_name,
            "logger":  record.name,
            "event":   record.message,
            "module":  record.module,
            "line":    record.lineno,
        }

        # Merge any extra fields the caller injected via extra={} or
        # keyword arguments forwarded by our LoggerAdapter subclass.
        for key, value in record.__dict__.items():
            if key not in _LOGRECORD_RESERVED_KEYS and not key.startswith("_"):
                log_obj[key] = value

        # Attach full exception traceback when present
        if record.exc_info:
            log_obj["exception"] = self.formatException(record.exc_info)
        elif record.exc_text:
            log_obj["exception"] = record.exc_text

        return json.dumps(log_obj, default=str, ensure_ascii=False)


class _StructuredLogger(logging.LoggerAdapter):
    """
    Thin adapter that lets callers pass structured fields as keyword arguments
    directly to the log method::

        log.info("zone_crossed", entity_id=7, zone="entrance", action="enter")

    Those kwargs are injected into the LogRecord's ``extra`` dict and flow
    through the formatter into the final JSON.
    """

    def process(
        self, msg: str, kwargs: dict[str, Any]
    ) -> tuple[str, dict[str, Any]]:
        # Pull any caller-supplied keyword args into `extra`
        extra = dict(self.extra or {})
        # Keywords that belong to logging.Logger.log(), not to us
        _logging_kwargs = {"exc_info", "stack_info", "stacklevel"}
        structured = {k: v for k, v in kwargs.items() if k not in _logging_kwargs}
        extra.update(structured)
        # Only keep logging-native kwargs in kwargs
        clean_kwargs = {k: v for k, v in kwargs.items() if k in _logging_kwargs}
        clean_kwargs["extra"] = extra
        return msg, clean_kwargs


def _bootstrap(level: str, service_name: str) -> None:
    """Configure the root logger exactly once per process."""
    global _LOGGING_INITIALIZED  # noqa: PLW0603
    if _LOGGING_INITIALIZED:
        return

    numeric_level = getattr(logging, level.upper(), logging.INFO)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(_JSONFormatter(service_name=service_name))

    root = logging.getLogger()
    root.setLevel(numeric_level)
    # Remove any pre-existing handlers (e.g. from uvicorn default setup)
    root.handlers.clear()
    root.addHandler(handler)

    _LOGGING_INITIALIZED = True


def get_logger(
    name: str,
    *,
    service_name: str | None = None,
    level: str | None = None,
) -> _StructuredLogger:
    """
    Return a structured JSON logger for the given *name*.

    Parameters
    ----------
    name:
        Typically ``__name__`` of the calling module.
    service_name:
        Human-readable service label that appears in every log line.
        Defaults to the ``SERVICE_NAME`` environment variable or ``"pipeline"``.
    level:
        Override log level for this call.  Defaults to the ``LOG_LEVEL``
        environment variable or ``"INFO"``.

    Returns
    -------
    _StructuredLogger
        A :class:`logging.LoggerAdapter` that accepts structured kwargs.

    Examples
    --------
    >>> log = get_logger(__name__)
    >>> log.info("event_emitted", entity_id=42, zone="entrance")
    {"timestamp": "...", "level": "INFO", "event": "event_emitted", ...}
    """
    import os  # deferred to avoid circular import at module level

    resolved_service = (
        service_name
        or os.environ.get("SERVICE_NAME", "pipeline")
    )
    resolved_level = level or os.environ.get("LOG_LEVEL", "INFO")

    _bootstrap(level=resolved_level, service_name=resolved_service)

    inner = logging.getLogger(name)
    return _StructuredLogger(inner, extra={})
