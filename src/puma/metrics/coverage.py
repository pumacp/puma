"""How many of the answers the metrics of a run are computed over."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

_NAMES = {"f1_macro": "F1", "mae": "MAE", "accuracy": "Accuracy"}


def partial_metrics_notice(read: int, total: int, metrics: Mapping[str, Any]) -> str | None:
    """Say that the metrics are over ``read`` of ``total`` answers, if some were left out.

    The answers that could not be read are left out of every metric.
    """
    if read >= total:
        return None
    if read == 0:
        return "No metrics: none of the answers could be read."
    name = next((n for key, n in _NAMES.items() if metrics.get(key) is not None), "Metrics")
    return (
        f"{name} over {read} of {total} answers. The other {total - read} could not be read "
        "and are left out, so do not compare it with a run where all were read."
    )


def run_metrics_notice(metrics: Mapping[str, Any]) -> str | None:
    """Return the notice of a run that has just finished, from its own metrics."""
    total = metrics.get("n_predictions", 1)
    read = round(total * (1 - metrics.get("parse_failure_rate", 0.0)))
    return partial_metrics_notice(read, total, metrics)
