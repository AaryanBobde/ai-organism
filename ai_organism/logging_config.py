"""Process-wide diagnostic logging.

AI Organism keeps tamper-evident *evidence* in the ``audit_log`` table, but
operators also need ordinary diagnostics — startup, backend failures, lock
contention, federation auth — on stderr. This configures the stdlib
``logging`` package once for the ``ai_organism`` logger namespace.

The level comes from ``AI_ORGANISM_LOG_LEVEL`` (default ``WARNING``) so a
production run stays quiet; set ``AI_ORGANISM_LOG_LEVEL=info`` or ``debug``
to open it up. Library code just does ``logging.getLogger(__name__)`` and
logs normally — those loggers are children of ``ai_organism`` and inherit
this configuration.
"""
from __future__ import annotations

import logging
import os

_CONFIGURED = False
_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"


def configure_logging(level: str | int | None = None, *, force: bool = False) -> None:
    """Attach a stderr handler to the ``ai_organism`` logger. Idempotent."""
    global _CONFIGURED
    if _CONFIGURED and not force:
        return
    raw = level if level is not None else os.environ.get("AI_ORGANISM_LOG_LEVEL", "WARNING")
    if isinstance(raw, str):
        resolved = logging.getLevelName(raw.strip().upper())
        if not isinstance(resolved, int):
            resolved = logging.WARNING
    else:
        resolved = int(raw)
    handler = logging.StreamHandler()  # stderr
    handler.setFormatter(logging.Formatter(_FORMAT))
    pkg_logger = logging.getLogger("ai_organism")
    pkg_logger.handlers.clear()
    pkg_logger.addHandler(handler)
    pkg_logger.setLevel(resolved)
    # Don't double-emit through the Python root logger.
    pkg_logger.propagate = False
    _CONFIGURED = True
