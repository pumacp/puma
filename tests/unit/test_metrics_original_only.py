"""The metrics of a run leave out the answers to perturbed questions."""

from __future__ import annotations

import pytest

from puma.orchestrator.runner import Runner
from puma.orchestrator.runspec import RunSpec


@pytest.mark.unit
def test_perturbed_answers_do_not_count_in_the_metrics(tmp_path) -> None:
    spec = RunSpec(id="t", scenario="triage_jira", models=["m:1b"], perturbations=["typos_5pct"])
    predictions = [
        {
            "gold_label": "Major",
            "parsed_label": label,
            "perturbation": perturbation,
            "latency_ms": 1.0,
        }
        for perturbation, label in [(None, "Major"), ("typos_5pct", "Minor")]
        for _ in range(4)
    ]
    metrics = Runner(spec, db_path=tmp_path / "puma.db")._compute_metrics(predictions)
    assert metrics["accuracy"] == 1.0
    assert metrics["n_predictions"] == 4
