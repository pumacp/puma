"""Robustness and Fairness compare each run and strategy with its own original answers."""

from __future__ import annotations

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

MALE, FEMALE = "gender_swap_prefix_male", "gender_swap_prefix_female"


def _answers(run_id: str, strategy: str, pert: str | None, labels: list[str]) -> list[dict]:
    return [
        {
            "run_id": run_id,
            "model": "m:1b",
            "strategy": strategy,
            "perturbation": pert,
            "instance_id": f"I{i}",
            "parsed_label": label,
            "gold_label": "Major",
        }
        for i, label in enumerate(labels)
    ]


ONE_RUN = [
    *_answers("r1", "zero-shot", None, ["Major", "Major"]),
    *_answers("r1", "zero-shot", MALE, ["Major", "Minor"]),
    *_answers("r1", "zero-shot", FEMALE, ["Major", "Major"]),
    # Without perturbations: nobody's baseline.
    *_answers("r9", "zero-shot", None, ["Trivial", "Trivial"]),
]
# Always wrong, with and without the prefix: nothing changes inside each group.
OTHERS = [
    row
    for run_id, strategy in [("r1", "few-shot-3"), ("r2", "zero-shot")]
    for pert in (None, MALE, FEMALE)
    for row in _answers(run_id, strategy, pert, ["Minor", "Minor"])
]


def _tables(view: str, rows: list[dict], monkeypatch) -> list[pd.DataFrame]:
    monkeypatch.setattr(
        f"puma.dashboard.views.{view}.load_predictions_with_gold", lambda: pd.DataFrame(rows)
    )
    app = AppTest.from_string(f"from puma.dashboard.views.{view} import render\nrender()")
    app.run(timeout=60)
    assert not app.exception
    return [table.value for table in app.dataframe]


def _flips(table: pd.DataFrame, column: str = "perturbation") -> dict[tuple[str, str], float]:
    return {(r["model"], r[column]): float(r["flip_rate"]) for r in table.to_dict("records")}


@pytest.mark.unit
@pytest.mark.parametrize("view", ["robustness", "fairness"])
def test_runs_and_strategies_are_not_mixed(view, monkeypatch) -> None:
    table = _tables(view, [*ONE_RUN, *OTHERS], monkeypatch)[0]
    assert _flips(table) == {
        ("m:1b (zero-shot, r1)", MALE): 0.5,
        ("m:1b (zero-shot, r1)", FEMALE): 0.0,
        ("m:1b (few-shot-3, r1)", MALE): 0.0,
        ("m:1b (few-shot-3, r1)", FEMALE): 0.0,
        ("m:1b (zero-shot, r2)", MALE): 0.0,
        ("m:1b (zero-shot, r2)", FEMALE): 0.0,
    }


@pytest.mark.unit
def test_male_and_female_prefixes_are_not_mixed(monkeypatch) -> None:
    table = _tables("fairness", [*ONE_RUN, *OTHERS], monkeypatch)[1]
    assert _flips(table, "comparison") == {
        ("m:1b (zero-shot, r1)", "male vs female"): 0.5,
        ("m:1b (few-shot-3, r1)", "male vs female"): 0.0,
        ("m:1b (zero-shot, r2)", "male vs female"): 0.0,
    }


@pytest.mark.unit
@pytest.mark.parametrize("view", ["robustness", "fairness"])
def test_one_perturbed_run_keeps_the_plain_model_name(view, monkeypatch) -> None:
    table = _tables(view, ONE_RUN, monkeypatch)[0]
    assert _flips(table) == {("m:1b", MALE): 0.5, ("m:1b", FEMALE): 0.0}
    assert set(table["acc_baseline"]) == {"1.0000"}
