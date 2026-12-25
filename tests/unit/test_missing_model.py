"""``puma run`` and ``puma validate-baseline`` stop before running without their model."""

from __future__ import annotations

import contextlib
from pathlib import Path

import httpx
import pytest
import respx
import yaml
from typer.testing import CliRunner

from puma.cli import app
from puma.models.client import LocalModel, ModelNotFound, OllamaUnreachable, require_local_models

runner = CliRunner()


def _ollama_with(monkeypatch, *present: str) -> None:
    def show(endpoint: str, name: str, timeout_s: float = 3.0) -> LocalModel:
        if name not in present:
            raise ModelNotFound(name)
        return LocalModel(name=name, size_bytes=1, digest="d", modified_at="")

    monkeypatch.setattr("puma.models.client.show_local_model", show)


def _output(result) -> str:
    text = result.output
    with contextlib.suppress(ValueError, AttributeError):
        text += result.stderr
    return " ".join(text.split())


@pytest.fixture
def spec(tmp_path: Path) -> str:
    path = tmp_path / "spec.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "id": "missing",
                "scenario": "triage_jira",
                "sample_size": 2,
                "models": ["qwen2.5:3b", "llama3.1:8b"],
            }
        ),
        encoding="utf-8",
    )
    return str(path)


@pytest.fixture
def no_run(monkeypatch):
    def fail(self):
        raise AssertionError("the run must not start")

    monkeypatch.setattr("puma.orchestrator.runner.Runner.run", fail)


@pytest.mark.unit
class TestRequireLocalModels:
    def test_missing_models_are_all_named_once(self, monkeypatch):
        _ollama_with(monkeypatch, "qwen2.5:3b")
        with pytest.raises(ModelNotFound) as exc:
            require_local_models("http://x", ["a:1", "qwen2.5:3b", "b:2", "a:1"])
        assert str(exc.value).count("ollama pull a:1") == 1
        assert "ollama pull b:2" in str(exc.value)
        assert "qwen2.5:3b" not in str(exc.value)

    @respx.mock
    @pytest.mark.parametrize("name", ["qwen2.5:3b", "QWEN2.5:3B", "library/qwen2.5:3b"])
    def test_every_name_that_ollama_accepts_passes(self, name):
        respx.post("http://x/api/show").mock(return_value=httpx.Response(200, json={}))
        respx.get("http://x/api/tags").mock(return_value=httpx.Response(200, json={"models": []}))
        require_local_models("http://x", [name])

    @respx.mock
    def test_ollama_decides_what_is_missing(self):
        respx.post("http://x/api/show").mock(return_value=httpx.Response(404, json={}))
        with pytest.raises(ModelNotFound):
            require_local_models("http://x", ["qwen2.5:3b"])


@pytest.mark.unit
@pytest.mark.usefixtures("no_run")
class TestCommands:
    def test_run_stops_and_says_how_to_get_the_model(self, monkeypatch, spec):
        _ollama_with(monkeypatch, "qwen2.5:3b")
        result = runner.invoke(app, ["run", spec], env={"COLUMNS": "200"})
        assert result.exit_code == 1
        assert "ollama pull llama3.1:8b" in _output(result)
        assert "qwen2.5:3b" not in _output(result).split("Missing", 1)[1]

    def test_run_stops_when_ollama_does_not_answer(self, monkeypatch, spec):
        def down(*args, **kwargs):
            raise OllamaUnreachable("Ollama not reachable at http://x")

        monkeypatch.setattr("puma.models.client.show_local_model", down)
        result = runner.invoke(app, ["run", spec], env={"COLUMNS": "200"})
        assert result.exit_code == 1
        assert "not reachable" in _output(result)

    def test_validate_baseline_is_not_a_failed_baseline(self, monkeypatch, spec):
        _ollama_with(monkeypatch)
        result = runner.invoke(app, ["validate-baseline", "--spec", spec], env={"COLUMNS": "200"})
        assert result.exit_code == 2
        assert "ollama pull qwen2.5:3b" in _output(result)
        assert "FAIL:" not in _output(result)


@pytest.mark.unit
def test_dry_run_needs_neither_ollama_nor_models(monkeypatch, spec):
    def down(*args, **kwargs):
        raise AssertionError("a dry run must not call Ollama")

    monkeypatch.setattr("puma.models.client.show_local_model", down)
    monkeypatch.setattr(
        "puma.orchestrator.runner.Runner.run",
        lambda self: {"run_id": "r", "n_predictions": 0, "metrics": {}},
    )
    result = runner.invoke(app, ["run", spec, "--dry-run"])
    assert result.exit_code == 0
