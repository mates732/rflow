"""Keep credentials out of rFlow's log.

Some vendors take the API key in the query string (Hunter, Reoon,
ZeroBounce), and httpx logs every request URL at INFO. A log the dashboard
shows (data/rflow.log) would put a key in a URL on screen. Two layers: httpx and httpcore only log warnings, and the
log file's handler masks any query value whose name looks like a secret.
"""

from __future__ import annotations

import logging
import re

# Loggers that print full request URLs at INFO/DEBUG.
NOISY_HTTP_LOGGERS = ("httpx", "httpcore")

# ?api_key=..., &apiKey=..., &token=..., &client_secret=..., &password=...
# Also the URL #fragment form (#token=...) the dashboard unlock link uses.
_SECRET_PARAM = re.compile(
    r"([?&][^=&\s#\"'<>]*(?:key|token|secret|password)[^=&\s#\"'<>]*=)[^&\s#\"'<>]+",
    re.IGNORECASE,
)
_SECRET_FRAGMENT = re.compile(
    r"([#][^=&\s#\"'<>]*(?:key|token|secret|password)[^=&\s#\"'<>]*=)[^&\s#\"'<>]+",
    re.IGNORECASE,
)

MASK = "***"


def redact(text: str) -> str:
    """Mask the values of secret-looking query/fragment parameters in text."""
    text = _SECRET_PARAM.sub(lambda m: m.group(1) + MASK, text)
    return _SECRET_FRAGMENT.sub(lambda m: m.group(1) + MASK, text)


_BEARER = re.compile(r"\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE)
_SECRET_ASSIGNMENT = re.compile(
    r"\b([A-Za-z0-9_]*(?:key|token|secret|password|passwd|credential)[A-Za-z0-9_]*)"
    r"(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|\S+)",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_LONG_OPAQUE = re.compile(r"\b[A-Za-z0-9_+/=-]{32,}\b")
_HOME_PATH = re.compile(r"/(?:Users|home)/[^/\s'\"]+")


def sanitize_error(text: str, limit: int = 200) -> str:
    """Exception text that is safe to show in the dashboard or the activity log.

    Masks credentials, bearer tokens, email addresses, long opaque strings and
    home-directory names, and keeps it to one bounded line."""
    cleaned = redact(str(text or ""))
    cleaned = _BEARER.sub(lambda m: m.group(1) + " " + MASK, cleaned)
    cleaned = _SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + m.group(2) + MASK, cleaned)
    cleaned = _EMAIL.sub("[email]", cleaned)
    cleaned = _LONG_OPAQUE.sub(MASK, cleaned)
    cleaned = _HOME_PATH.sub("~", cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def quiet_http_loggers() -> None:
    for name in NOISY_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


class RedactSecrets(logging.Filter):
    """Rewrites each record so no secret query value reaches the handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except (ValueError, TypeError, OSError):
            return True  # a broken record is logging's problem, not ours
        cleaned = redact(message)
        if cleaned != message:
            record.msg, record.args = cleaned, None
        if record.exc_info and not record.exc_text:
            # httpx errors carry the full URL in their text.
            record.exc_text = logging.Formatter().formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact(record.exc_text)
        if record.stack_info:
            record.stack_info = redact(record.stack_info)
        return True
