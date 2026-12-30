"""``puma run`` warns about settings that validate but do not do what they say."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from puma.cli import app
from puma.orchestrator import runner as runner_module
from puma.orchestrator.runspec import RunSpec
from puma.orchestrator.spec_warnings import spec_warnings


def _spec(**values) -> dict:
    return {"id": "t", "scenario": "triage_jira", "models": ["m:1b"], **values}


CASES = [
    (_spec(adaptation={"strategy": ["one-shot"]}), "one-shot"),
    (_spec(adaptation={"strategy": ["few-shot-3"]}), "few-shot-3"),
    (_spec(adaptation={"strategy": ["few-shot-8"]}), "few-shot-8"),
    (_spec(adaptation={"strategy": ["cot-few-shot"]}), "cot-few-shot"),
    (
        _spec(adaptation={"strategy": ["self-consistency"]}, inference={"temperature": 0.7}),
        "self-consistency",
    ),
    (_spec(adaptation={"strategy": ["egi"]}), "egi"),
    (_spec(scenario="prioritization_jira"), "prioritization_jira"),
    (_spec(models=["a:1b", "b:1b"]), "2 model(s) and 1 strategy(ies)"),
    (_spec(adaptation={"strategy": ["zero-shot", "rcoif"]}), "1 model(s) and 2 strategy(ies)"),
    (_spec(repeat=3), "repeat"),
    (_spec(inference={"format": "json"}), "inference.format"),
]


@pytest.mark.unit
@pytest.mark.parametrize(("values", "name"), CASES)
def test_each_setting_is_reported(values, name) -> None:
    (warning,) = spec_warnings(RunSpec(**values))
    assert name in warning


@pytest.mark.unit
def test_several_settings_are_all_reported() -> None:
    values = _spec(adaptation={"strategy": ["zero-shot", "one-shot", "egi"]}, repeat=2)
    assert len(spec_warnings(RunSpec(**values))) == 4  # and the mix of strategies


@pytest.mark.unit
def test_valid_settings_give_no_warning() -> None:
    for strategy in ("zero-shot", "zero-shot-cot", "rcoif", "contextual-anchoring"):
        for scenario in ("triage_jira", "estimation_tawos"):
            spec = RunSpec(**_spec(scenario=scenario, adaptation={"strategy": [strategy]}))
            assert spec_warnings(spec) == []


@pytest.fixture
def run_cli(tmp_path: Path, monkeypatch):
    """Run ``puma run`` with a runner that does nothing."""

    class FakeRunner:
        def __init__(self, *args, **kwargs) -> None: ...

        def run(self) -> dict:
            return {"run_id": "fake", "n_predictions": 0, "metrics": {}}

    monkeypatch.setattr(runner_module, "Runner", FakeRunner)

    def invoke(values: dict, *args: str):
        path = tmp_path / "spec.yaml"
        path.write_text(yaml.safe_dump(values))
        return CliRunner().invoke(app, [*args, "run", str(path), "--dry-run"])

    return invoke


@pytest.mark.unit
@pytest.mark.parametrize("args", [(), ("--quiet",)])
def test_run_warns_on_stderr_and_does_not_stop(run_cli, args) -> None:
    result = run_cli(_spec(adaptation={"strategy": ["few-shot-3"]}), *args)
    assert result.exit_code == 0, result.output
    assert "Run complete: fake" in result.stdout
    assert "few-shot-3" in result.stderr
    assert "few-shot-3" not in result.stdout


@pytest.mark.unit
def test_run_is_silent_for_a_valid_spec(run_cli) -> None:
    result = run_cli(_spec())
    assert result.exit_code == 0, result.output
    assert "Warning" not in result.stderr
