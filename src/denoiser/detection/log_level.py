"""
Log-level escalation for anomaly scoring.

Embedding distance measures topic, not outcome: "DB timeout waiting for
connection" sits close to "DB query executed in 5ms". When a line is at ERROR
or worse and its nearest baseline pattern was milder, the baseline has never
seen that failure, however close the words are.
"""

from __future__ import annotations

import re
from typing import Any

from denoiser.levels import LEVEL_RANK, level_from_text

_ERROR = LEVEL_RANK["ERROR"]
# A stack trace or "SomethingError:" with no level token is still an error.
_ERROR_WORDS = re.compile(r"\bTraceback \(most recent call last\)|\b\w*(?:Exception|Error):")


def level_rank(text: str | None) -> int | None:
    """The rank (DEBUG=0 … FATAL=4) of the level a line states, or None."""
    level = level_from_text(text)
    if level in LEVEL_RANK:
        return LEVEL_RANK[level]
    if text and _ERROR_WORDS.search(text):
        return _ERROR
    return None


def pattern_level(templates: list[str]) -> int | None:
    """The worst level among a pattern's templates, or None when none states one."""
    ranks = [r for r in map(level_rank, templates) if r is not None]
    return max(ranks) if ranks else None


def baseline_level(row: dict[str, Any]) -> int | None:
    """The worst level a stored baseline pattern has seen.

    Baselines built before ``max_level`` was stored only have the
    representative line to go on.
    """
    stored = row.get("max_level")
    return int(stored) if stored is not None else level_rank(row.get("representative_template"))


def is_new_failure(rank: int | None, baseline_rank: int | None) -> bool:
    """True when ``rank`` is ERROR or worse and the baseline pattern never went that high."""
    if rank is None or rank < _ERROR:
        return False
    return baseline_rank is None or baseline_rank < rank
