"""The analysis scripts read what the runner stores and do not mix runs."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"


def _script(name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / f"{name}.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def db(tmp_path: Path):
    path = tmp_path / "puma.db"
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE runs (run_id TEXT, started_at TEXT);
        CREATE TABLE instances (instance_id TEXT, dataset TEXT, gold_label TEXT);
        CREATE TABLE metrics (run_id TEXT, metric_name TEXT, value REAL, scope TEXT);
        CREATE TABLE predictions (run_id TEXT, instance_id TEXT, model TEXT, strategy TEXT,
                                  parsed_label TEXT, perturbation TEXT);
        """
    )
    yield path, con
    con.close()


def _add_run(con, run_id, model, labels, *, dataset, day, metric=None, pert=None, strategy="s"):
    con.execute(
        "INSERT INTO runs SELECT ?, ? WHERE NOT EXISTS (SELECT 1 FROM runs WHERE run_id = ?)",
        (run_id, day, run_id),
    )
    for i, label in enumerate(labels):
        con.execute(
            "INSERT INTO predictions VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, f"{dataset}-{i}", model, strategy, label, pert),
        )
    if metric:
        con.execute("INSERT INTO metrics VALUES (?, ?, ?, 'global')", (run_id, *metric))
    con.commit()


@pytest.mark.unit
def test_wilcoxon_ranks_estimation_by_the_stored_mae(db, capsys) -> None:
    path, con = db
    for i in range(10):
        con.execute(
            "INSERT INTO instances VALUES (?, 'estimation_tawos', '3.0')",
            (f"estimation_tawos-{i}",),
        )
        con.execute(
            "INSERT INTO instances VALUES (?, 'triage_jira', 'Major')", (f"triage_jira-{i}",)
        )
    right, wrong = ["3.0"] * 10, ["5.0"] * 10
    _add_run(con, "x_e1", "good", right, dataset="estimation_tawos", day="1", metric=("mae", 0.0))
    _add_run(con, "x_e2", "bad", wrong, dataset="estimation_tawos", day="1", metric=("mae", 2.0))
    # Later triage runs of the same models must not replace the estimation ones.
    for run_id, model in (("x_t1", "good"), ("x_t2", "bad")):
        _add_run(
            con,
            run_id,
            model,
            ["Major"] * 10,
            dataset="triage_jira",
            day="2",
            metric=("f1_macro", 1.0),
        )
    _script("wilcoxon_topmodels").run_analysis(path, "x_", ["estimation_tawos"], 3)
    out = capsys.readouterr().out
    assert out.index("good: 0.0000") < out.index("bad: 2.0000")
    assert "good vs bad" in out
    assert "mean_diff=+1.000" in out


@pytest.mark.unit
def test_wilcoxon_does_not_rank_a_scenario_with_the_runs_of_another(db, capsys) -> None:
    path, con = db
    con.execute("INSERT INTO instances VALUES ('triage_jira-0', 'triage_jira', 'Major')")
    _add_run(con, "x_t1", "m", ["Major"], dataset="triage_jira", day="1", metric=("f1_macro", 1.0))
    _script("wilcoxon_topmodels").run_analysis(path, "x_", ["prioritization_jira"], 3)
    assert "no models matched" in capsys.readouterr().out


@pytest.mark.unit
def test_bias_compares_each_run_and_strategy_with_its_own_baseline(db) -> None:
    _, con = db
    for i in range(2):
        con.execute(
            "INSERT INTO instances VALUES (?, 'triage_jira', 'Major')", (f"triage_jira-{i}",)
        )
    major, minor = ["Major"] * 2, ["Minor"] * 2
    for run_id, strategy, base, perturbed in (
        ("b_1", "zero-shot", major, minor),
        ("b_1", "rcoif", minor, minor),
        ("b_2", "zero-shot", major, major),
    ):
        for labels, pert in ((base, None), (perturbed, "typos_5pct")):
            _add_run(
                con,
                run_id,
                "m",
                labels,
                dataset="triage_jira",
                day="1",
                pert=pert,
                strategy=strategy,
            )
    bias = _script("bias_analysis")
    rows = bias._disparity_table(bias._fetch_predictions(con, "b_"))
    assert {r["model"]: r["flip_rate"] for r in rows} == {
        "m (zero-shot, b_1)": 1.0,
        "m (rcoif, b_1)": 0.0,
        "m (zero-shot, b_2)": 0.0,
    }


@pytest.mark.unit
def test_bias_keeps_the_plain_model_name_when_there_is_one_run(db) -> None:
    _, con = db
    con.execute("INSERT INTO instances VALUES ('triage_jira-0', 'triage_jira', 'Major')")
    for label, pert in (("Major", None), ("Minor", "typos_5pct")):
        _add_run(con, "b_1", "m", [label], dataset="triage_jira", day="1", pert=pert)
    bias = _script("bias_analysis")
    (row,) = bias._disparity_table(bias._fetch_predictions(con, "b_"))
    assert row["model"] == "m"


@pytest.mark.unit
def test_load_metrics_passes_run_ids_as_parameters(db) -> None:
    from puma.dashboard.data import load_metrics

    path, con = db
    quoted = "it's_a_run"
    for run_id in (quoted, "r2", "r3"):
        con.execute("INSERT INTO metrics VALUES (?, 'mae', 1.0, 'global')", (run_id,))
    con.commit()
    assert set(load_metrics(path, run_ids=[quoted, "r2"])["run_id"]) == {quoted, "r2"}
    assert load_metrics(path, run_ids=["') OR 1=1 --"]).empty
    assert len(load_metrics(path)) == 3
