"""PUMA says when the metrics are over fewer answers than questions."""

from __future__ import annotations

import pytest
import yaml
from typer.testing import CliRunner

from puma.cli import app
from puma.metrics.coverage import partial_metrics_notice, run_metrics_notice
from tests.unit.test_resume_runs import SPEC, ollama  # noqa: F401


@pytest.mark.unit
def test_notice_only_when_an_answer_is_left_out() -> None:
    metrics = {"f1_macro": 0.7, "accuracy": 0.8}
    notice = partial_metrics_notice(31, 200, metrics)
    assert notice is not None and notice.startswith("F1 over 31 of 200 answers.")
    assert partial_metrics_notice(200, 200, metrics) is None
    assert "MAE over 1 of 2" in str(partial_metrics_notice(1, 2, {"mae": 2.0}))
    assert "none of the answers" in str(run_metrics_notice({"parse_failure_rate": 1.0}))
    assert run_metrics_notice({}) is None


@pytest.mark.unit
def test_run_says_over_how_many_answers_the_metrics_are(
    ollama,  # noqa: F811
    tmp_path,
) -> None:
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump({**SPEC, "sample_size": 10}))
    args = ["run", str(path), "--ollama-host", ollama.url, "--db", str(tmp_path / "puma.db")]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    # 10 questions, 2 models and 2 strategies; the perturbed answers do not count.
    assert "of 40 answers" in result.stderr
    assert "of 40 answers" not in result.stdout

    # Two runs in the same second have the same identifier, so they need two databases.
    args[-1] = str(tmp_path / "dry-run.db")
    result = CliRunner().invoke(app, [*args, "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "answers" not in result.stderr
