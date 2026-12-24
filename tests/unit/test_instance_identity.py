"""Instances keep the same identity, text and hash across runs (D22, D29)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import puma.orchestrator.runner as runner_mod
from puma.community.integrity import compute_predictions_hash
from puma.orchestrator.runspec import RunSpec
from puma.scenarios.estimation_tawos import EstimationTawosScenario, parse_story_points
from puma.scenarios.prioritization_jira import PrioritizationJiraScenario
from puma.scenarios.triage_jira import TriageJiraScenario
from puma.storage.db import session_scope

SCENARIOS = ["triage_jira", "estimation_tawos", "prioritization_jira"]


def _dry_run(scenario: str, db: Path, **extra) -> str:
    spec = RunSpec(
        id=f"identity_{scenario}", scenario=scenario, sample_size=8, models=["m"], **extra
    )
    run = runner_mod.Runner(spec, db_path=db, dry_run=True, quiet=True, summary=False)
    run.run()
    with session_scope() as session:
        return compute_predictions_hash(session=session, run_id=run.run_id)


@pytest.fixture(autouse=True)
def _results_in_tmp(tmp_path, monkeypatch):
    monkeypatch.setattr(runner_mod, "RESULTS_ROOT", tmp_path / "results")


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_two_runs_have_the_same_hash(tmp_path, scenario):
    assert _dry_run(scenario, tmp_path / "a.db") == _dry_run(scenario, tmp_path / "b.db")


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_text_is_stored_and_perturbations_share_the_instance(tmp_path, scenario):
    db = tmp_path / "a.db"
    _dry_run(scenario, db, perturbations=["case_upper"])
    with sqlite3.connect(db) as conn:
        texts = [r[0] for r in conn.execute("SELECT input_text FROM instances")]
        pairs = conn.execute("SELECT COUNT(*) FROM predictions GROUP BY instance_id").fetchall()
    assert len(texts) == 8
    assert all(texts)
    assert pairs == [(2,)] * 8


def test_missing_text_is_filled_in_by_a_later_run(tmp_path):
    db = tmp_path / "a.db"
    _dry_run("triage_jira", db)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE instances SET input_text = ''")
    conn.close()
    _dry_run("triage_jira", db, inference={"max_tokens": 128})
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM instances WHERE input_text = ''").fetchone() == (
            0,
        )


def test_ids_are_unique_and_fit_the_columns():
    for scenario, n in (
        (EstimationTawosScenario(), 10**6),
        (TriageJiraScenario(), 200),
        (PrioritizationJiraScenario(), 100),
    ):
        rows = scenario.sample(n).to_dict("records")
        ids = [scenario.instance_id(r) for r in rows]
        assert len(set(ids)) == len(rows)
        assert max(map(len, ids)) <= 64
        assert max(len(scenario.source_id(r)) for r in rows) <= 128


def test_project_is_recoverable_from_source_id():
    scenario = EstimationTawosScenario()
    for row in scenario.sample(20).to_dict("records"):
        assert scenario.source_id(row).split("/")[0] == row["project_key"]


@pytest.mark.parametrize("response", ["3", "3.0", "3.00", "4", "2.6"])
def test_story_points_have_one_string_form(response):
    assert str(parse_story_points(response)) == "3.0"
