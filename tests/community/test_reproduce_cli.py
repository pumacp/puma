"""Tests for ``puma community reproduce`` with a fake model."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from puma.adaptation.strategies import get_strategy
from puma.cli import app
from puma.community import reproduce_cli
from puma.community.verify_cli import hash_predictions_jsonl
from puma.models.client import LocalModel
from puma.scenarios.estimation_tawos import EstimationTawosScenario
from puma.scenarios.prioritization_jira import PrioritizationJiraScenario
from puma.scenarios.triage_jira import TriageJiraScenario

RUN = {
    "scenario": "triage_jira",
    "strategy": "zero_shot",
    "model": "qwen2.5:3b",
    "n_instances": 200,
    "seed": 42,
    "temperature": 0.0,
}


@pytest.fixture
def submission(tmp_path: Path, monkeypatch) -> Path:
    """An honest submission of a model that always answers Major."""
    scenario, strategy = TriageJiraScenario(), get_strategy("zero-shot")
    rows = scenario.sample(200, seed=42).to_dict("records")
    write(
        tmp_path / "id.json",
        [
            {
                "instance_id": row["issue_key"],
                "predicted_label": "Major",
                "predicted_value": None,
                "prompt_hash": hashlib.sha256(
                    strategy.build_prompt(scenario, row).encode()
                ).hexdigest()[:16],
            }
            for row in rows
        ],
    )
    monkeypatch.setattr(
        reproduce_cli, "list_local_models", lambda **k: [LocalModel("qwen2.5:3b", 1, "d1", "")]
    )
    answer = SimpleNamespace(generate_sync=lambda **k: SimpleNamespace(response="Major"))
    monkeypatch.setattr(reproduce_cli, "client_for_model", lambda *a, **k: answer)
    return tmp_path / "id.json"


def write(path: Path, predictions: list[dict], **run) -> None:
    predictions_path = path.with_name("id.predictions.jsonl")
    predictions_path.write_text("".join(json.dumps(p) + "\n" for p in predictions))
    integrity = {"predictions_summary_hash": hash_predictions_jsonl(predictions_path)}
    path.write_text(json.dumps({"run_metadata": {**RUN, **run}, "integrity": integrity}))


def predictions_of(path: Path) -> list[dict]:
    text = path.with_name("id.predictions.jsonl").read_text()
    return [json.loads(line) for line in text.splitlines()]


def run(path: Path, *args: str):
    return CliRunner().invoke(app, ["community", "reproduce", str(path), *args])


def test_honest_submission_is_reproduced(submission: Path) -> None:
    result = run(submission)
    assert result.exit_code == 0, result.stdout
    assert "20 of 20" in result.stdout


def test_invented_predictions_are_not_reproduced(submission: Path) -> None:
    """Copying the correct labels gives a perfect score that the model does not have."""
    labels = {r["issue_key"]: r["priority"] for r in rows_of_scenario()}
    invented = [
        {**p, "predicted_label": labels[p["instance_id"]]} for p in predictions_of(submission)
    ]
    write(submission, invented)
    result = run(submission, "--sample-seed", "1")
    assert result.exit_code == 1, result.stdout
    assert "not reproduced" in result.stdout


def rows_of_scenario() -> list[dict]:
    return TriageJiraScenario().sample(200, seed=42).to_dict("records")


def test_different_prompt_or_unknown_model_is_not_checked(submission: Path) -> None:
    predictions = predictions_of(submission)
    write(submission, [{**p, "prompt_hash": "0" * 16} for p in predictions])
    assert run(submission).exit_code == 2
    write(submission, predictions, model="other:1b")
    result = run(submission)
    assert result.exit_code == 2
    assert "ollama pull other:1b" in result.stdout


def test_record_adds_the_result_to_the_sidecar(submission: Path) -> None:
    assert run(submission, "--record").exit_code == 2  # not verified yet
    sidecar = submission.with_name("id.verified.json")
    sidecar.write_text('{"verified": true}')
    assert run(submission, "--record", "--sample", "5").exit_code == 0
    data = json.loads(sidecar.read_text())
    assert data["verified"] is True
    assert (data["reproduction"]["matched"], data["reproduction"]["sampled"]) == (5, 5)
    assert data["reproduction"]["model_digest"] == "d1"


@pytest.mark.parametrize(
    ("name", "scenario_class", "answer", "label"),
    [
        ("triage_jira", TriageJiraScenario, "Major", "Major"),
        ("effort_tawos", EstimationTawosScenario, "3", "3.0"),
        ("prioritization_jira", PrioritizationJiraScenario, "A", "A"),
    ],
)
def test_every_scenario_can_be_reproduced(
    submission: Path, monkeypatch, name, scenario_class, answer, label
) -> None:
    scenario, strategy = scenario_class(), get_strategy("zero-shot")
    write(
        submission,
        [
            {
                "instance_id": scenario.instance_id(row),
                "predicted_label": label,
                "predicted_value": None,
                "prompt_hash": hashlib.sha256(
                    strategy.build_prompt(scenario, row).encode()
                ).hexdigest()[:16],
            }
            for row in scenario.sample(30, seed=42).to_dict("records")
        ],
        scenario=name,
        n_instances=30,
    )
    client = SimpleNamespace(generate_sync=lambda **k: SimpleNamespace(response=answer))
    monkeypatch.setattr(reproduce_cli, "client_for_model", lambda *a, **k: client)
    result = run(submission)
    assert result.exit_code == 0, result.stdout
    assert "20 of 20" in result.stdout
