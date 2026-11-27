"""Structured audit logging for the Churn Dashboard.

One JSON object per line. Records carry metadata only (who, what, when, file
hashes, row counts) - never client codes, symbols, quantities or values.
"""
import json
import logging
import sys
from datetime import datetime, timezone

_LOGGER_NAME = "churn.audit"


def get_audit_logger(file_path=None, name=_LOGGER_NAME):
    """Return the audit logger (stdout, plus an optional file). Safe to call on every Streamlit rerun."""
    logger = logging.getLogger(name)
    if logger.handlers:
        return logger

    logger.setLevel(logging.INFO)
    logger.propagate = False
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(stream)

    if file_path:
        try:
            file_handler = logging.FileHandler(file_path, encoding="utf-8")
            file_handler.setFormatter(logging.Formatter("%(message)s"))
            logger.addHandler(file_handler)
        except OSError:
            logger.warning(build_record("audit_file_unavailable", "system", "-"))
    return logger


def build_record(event, user, session_id, **fields):
    """Serialise one event as a single-line JSON string (json.dumps escapes newlines, preventing log injection)."""
    record = {
        "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "event": event,
        "user": user,
        "session": session_id,
        **fields,
    }
    return json.dumps(record, default=str, sort_keys=True)


def audit_event(logger, event, user, session_id, **fields):
    logger.info(build_record(event, user, session_id, **fields))
