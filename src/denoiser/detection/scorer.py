"""
Out-of-distribution anomaly detection and novelty scoring.
"""

from __future__ import annotations

import numpy as np

from denoiser.baselines.manager import BaselineManager
from denoiser.config import AnomalyLabel, settings
from denoiser.detection.log_level import baseline_level, is_new_failure, level_rank
from denoiser.detection.models import AnomalyResult, severity_rank
from denoiser.logging import get_logger

logger = get_logger(__name__)


class AnomalyScorer:
    """Scores log templates against a historical baseline."""

    def __init__(self, baseline_manager: BaselineManager) -> None:
        self.baseline = baseline_manager

        # Load thresholds from config
        self.thresh_low = settings.anomaly_threshold_low
        self.thresh_medium = settings.anomaly_threshold_medium
        self.thresh_high = settings.anomaly_threshold_high

    def _classify(self, distance: float) -> AnomalyLabel:
        """Classify a distance score into an AnomalyLabel based on thresholds."""
        if distance >= self.thresh_high:
            return AnomalyLabel.HIGH_RISK_ANOMALY
        elif distance >= self.thresh_medium:
            return AnomalyLabel.NEW_PATTERN
        elif distance >= self.thresh_low:
            return AnomalyLabel.RARE_KNOWN
        else:
            return AnomalyLabel.KNOWN

    def score_batch(
        self, templates: list[str], vectors: np.ndarray
    ) -> list[AnomalyResult]:
        """Score a batch of vectors against the baseline.

        Parameters
        ----------
        templates : list[str]
            The normalized templates.
        vectors : np.ndarray
            The corresponding embeddings.

        Returns
        -------
        list[AnomalyResult]
            The scoring results for each template.
        """
        if not templates:
            return []

        logger.debug("Scoring batch against baseline", extra={"count": len(templates)})
        self.baseline.check_compatible()

        # Search the baseline (k=1 nearest neighbor)
        # Returns list of lists of dicts: [ [ {"_distance": 0.1, "cluster_id": 5, ...} ] ]
        search_results = self.baseline.search(vectors, k=1)

        results: list[AnomalyResult] = []
        for i, res_list in enumerate(search_results):
            template = templates[i]

            if not res_list:
                # Edge case: empty baseline
                results.append(
                    AnomalyResult(
                        template=template,
                        distance=1.0,  # Max distance
                        label=AnomalyLabel.HIGH_RISK_ANOMALY,
                    )
                )
                continue

            nearest = res_list[0]
            # Cosine distance (see BaselineManager.search), the unit the
            # thresholds are written in.
            distance = float(nearest.get("_distance", 1.0))

            label = self._classify(distance)
            reason: str | None = None

            # Distance measures topic, not outcome: an ERROR next to a
            # baseline of DEBUG lines about the same component is a failure the
            # baseline never saw. It is at least a new pattern.
            if severity_rank(label) < severity_rank(AnomalyLabel.NEW_PATTERN) and is_new_failure(
                level_rank(template), baseline_level(nearest)
            ):
                label = AnomalyLabel.NEW_PATTERN
                reason = "error level not seen in nearest baseline pattern"

            # An acknowledged cluster is one the team has looked at and called
            # safe. A template that sits near it is that same known event, so
            # it is not a new pattern. Something past the high-risk threshold,
            # or a new failure level, is not that event and is left alone.
            acknowledged = False
            if (
                nearest.get("is_acknowledged")
                and reason is None
                and label not in (AnomalyLabel.KNOWN, AnomalyLabel.HIGH_RISK_ANOMALY)
            ):
                label = AnomalyLabel.KNOWN
                acknowledged = True

            results.append(
                AnomalyResult(
                    template=template,
                    distance=distance,
                    label=label,
                    nearest_cluster_id=nearest.get("cluster_id"),
                    nearest_template=nearest.get("representative_template"),
                    nearest_label=nearest.get("label"),
                    acknowledged=acknowledged,
                    reason=reason,
                )
            )

        return results
