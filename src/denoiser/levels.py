"""
The platform's log-level vocabulary and the one parser for levels written in text.

Five canonical names: DEBUG, INFO, WARN, ERROR, FATAL. The Explore histogram
hardcodes its colours and stack order on exactly these, so aliases (WARNING,
CRITICAL, syslog numbers) map onto them rather than extending the set.
"""

from __future__ import annotations

import re

LEVEL_ALIASES: dict[str, str] = {
    "TRACE": "DEBUG", "DEBUG": "DEBUG", "DBG": "DEBUG",
    "INFO": "INFO", "INFORMATION": "INFO", "INFORMATIONAL": "INFO", "NOTICE": "INFO",
    "WARN": "WARN", "WARNING": "WARN",
    "ERR": "ERROR", "ERROR": "ERROR",
    "CRIT": "FATAL", "CRITICAL": "FATAL", "FATAL": "FATAL",
    "ALERT": "FATAL", "EMERGENCY": "FATAL", "EMERG": "FATAL", "PANIC": "FATAL",
    # Syslog numeric severities (RFC 5424): 0 emerg … 7 debug.
    "0": "FATAL", "1": "FATAL", "2": "FATAL", "3": "ERROR",
    "4": "WARN", "5": "INFO", "6": "INFO", "7": "DEBUG",
}

#: Least to most severe.
LEVEL_RANK: dict[str, int] = {"DEBUG": 0, "INFO": 1, "WARN": 2, "ERROR": 3, "FATAL": 4}

_NAMES = "DEBUG|TRACE|INFO|NOTICE|WARN|WARNING|ERR|ERROR|CRIT|CRITICAL|FATAL|ALERT|EMERG|EMERGENCY|PANIC"

# Severity written into the log line itself, which is how every plain-text
# logger does it: "[ERROR]", "ERROR:", or a bare uppercase token. Bracketed and
# colon-suffixed forms are matched case-insensitively (docker's "[info]"), while
# a bare token must be uppercase — otherwise prose like "no errors found" would
# be filed as an ERROR.
_MESSAGE_LEVEL_PATTERN = re.compile(
    rf"\[\s*({_NAMES})\s*\]|\b({_NAMES})\s*:|\b({_NAMES})\b",
    re.IGNORECASE,
)

# key=value and JSON forms written into a line: level=error, "level":"warn".
_FIELD_PATTERN = re.compile(
    r"""\b(?:level|severity|severity_text|lvl|levelname)["']?\s*[:=]\s*["']?([A-Za-z]+)""",
    re.IGNORECASE,
)


def canonical_level(value: str) -> str:
    """A level name or alias in the platform vocabulary (unknown names pass through upper-cased)."""
    raw = value.strip().upper()
    return LEVEL_ALIASES.get(raw, raw)


def level_from_text(message: str | None) -> str | None:
    """The canonical level a log line states, or None when it states none."""
    if not message:
        return None
    head = message[:500]

    field = _FIELD_PATTERN.search(head)
    if field and field.group(1).upper() in LEVEL_ALIASES:
        return canonical_level(field.group(1))

    for match in _MESSAGE_LEVEL_PATTERN.finditer(head):
        bracketed, colon_suffixed, bare = match.group(1), match.group(2), match.group(3)
        token = bracketed or colon_suffixed
        if token is None:
            # A bare token is only trusted when the logger wrote it uppercase.
            if bare is None or bare != bare.upper():
                continue
            token = bare
        return canonical_level(token)
    return None
