"""
Data models for anomaly detection results.
"""

from __future__ import annotations

import dataclasses

from denoiser.config import AnomalyLabel


@dataclasses.dataclass(slots=True)
class AnomalyResult:
    """Represents the anomaly scoring result for a specific log template.

    Attributes
    ----------
    template : str
        The normalized log template.
    distance : float
        The distance metric to the nearest known baseline centroid.
    label : AnomalyLabel
        The classification (KNOWN, NEW_PATTERN, HIGH_RISK_ANOMALY, etc.).
    nearest_cluster_id : int | None
        The ID of the nearest baseline cluster, if a baseline was used.
    nearest_template : str | None
        The representative template of the nearest baseline cluster.
    nearest_label : str | None
        The human label on the nearest baseline cluster, if one was set.
    acknowledged : bool
        True when the label was lowered to KNOWN because the nearest baseline
        cluster was acknowledged as safe.
    """

    template: str
    distance: float
    label: AnomalyLabel
    nearest_cluster_id: int | None = None
    nearest_template: str | None = None
    nearest_label: str | None = None
    acknowledged: bool = False
    reason: str | None = None


# Least to most severe. The one ordering for scoring, sorting, display and
# --fail-on-anomaly.
SEVERITY_ORDER: list[AnomalyLabel] = [
    AnomalyLabel.KNOWN,
    AnomalyLabel.RARE_KNOWN,
    AnomalyLabel.NEW_PATTERN,
    AnomalyLabel.HIGH_RISK_ANOMALY,
]


def severity_rank(label: AnomalyLabel) -> int:
    return SEVERITY_ORDER.index(label)
