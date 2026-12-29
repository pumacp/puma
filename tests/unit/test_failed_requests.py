"""``puma run`` says how many requests to Ollama failed; the exit code does not change."""

from __future__ import annotations

import pytest
import yaml
from typer.testing import CliRunner

from puma.cli import app
from tests.unit.test_resume_runs import SPEC, TOTAL, _cut, new_runner, ollama  # noqa: F401


def _fail(fake, calls: set[int]) -> None:
    """Close the connection without an answer in these calls, and stay reachable."""
    count = iter(range(10_000))

    def before_answer() -> None:
        if next(count) in calls:
            raise ConnectionError

    fake.before_answer = before_answer


@pytest.fixture(autouse=True)
def one_attempt(monkeypatch) -> None:
    from puma.orchestrator import runner
    from puma.runtime.retry import RetryPolicy

    monkeypatch.setattr(runner, "DEFAULT_POLICY", RetryPolicy(max_attempts=1))


@pytest.mark.unit
@pytest.mark.parametrize("failed", [set(), {2, 5, 6}, set(range(TOTAL))])
def test_run_says_how_many_requests_failed(ollama, tmp_path, failed) -> None:  # noqa: F811
    _fail(ollama, failed)
    path = tmp_path / "spec.yaml"
    path.write_text(yaml.safe_dump(SPEC))
    args = ["run", str(path), "--ollama-host", ollama.url, "--db", str(tmp_path / "puma.db")]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    notice = f"{len(failed)} of {TOTAL} requests to Ollama failed"
    assert (notice in result.stderr) == bool(failed)
    assert ("error: Server disconnected" in result.stderr) == bool(failed)
    assert "requests to Ollama failed" not in result.stdout


@pytest.mark.unit
def test_failures_before_a_cut_are_counted(new_runner, ollama) -> None:  # noqa: F811
    _fail(ollama, {1})
    run_id = _cut(new_runner(), 4)
    (error,) = new_runner(resume=run_id).run()["request_errors"]
    assert error.startswith("Server disconnected")
