"""CLI-level tests for the `puma models` discovery sub-group (US-12.14)."""

from __future__ import annotations

import httpx
import pytest
from typer.testing import CliRunner

from puma.cli import app
from puma.models.client import (
    LocalModel,
    ModelNotFound,
    OllamaUnreachable,
    delete_local_model,
)

runner = CliRunner()

_WIDE = {"COLUMNS": "200"}


def _models() -> list[LocalModel]:
    return [
        LocalModel(
            name="qwen2.5:3b",
            size_bytes=1_900_000_000,
            digest="d1",
            modified_at="2026-05-20",
            parameter_size="3.1B",
            quantization="Q4_K_M",
            family="qwen2",
        ),
        LocalModel(
            name="mistral:7b",
            size_bytes=4_400_000_000,
            digest="d2",
            modified_at="2026-05-01",
            parameter_size="7B",
            quantization="Q4_0",
            family="llama",
        ),
    ]


@pytest.mark.unit
class TestModelsCli:
    def test_models_list_exit_0_with_table(self, monkeypatch):
        monkeypatch.setattr("puma.models.client.list_local_models", lambda **k: _models())
        result = runner.invoke(app, ["models", "list"], env=_WIDE)
        assert result.exit_code == 0
        assert "qwen2.5:3b" in result.stdout

    def test_models_list_exit_1_when_ollama_unreachable(self, monkeypatch):
        def boom(**k):
            raise OllamaUnreachable("down")

        monkeypatch.setattr("puma.models.client.list_local_models", boom)
        result = runner.invoke(app, ["models", "list"])
        assert result.exit_code == 1

    def test_models_show_exit_0_with_panel(self, monkeypatch):
        monkeypatch.setattr("puma.models.client.show_local_model", lambda **k: _models()[0])
        result = runner.invoke(app, ["models", "show", "qwen2.5:3b"], env=_WIDE)
        assert result.exit_code == 0
        assert "qwen2.5:3b" in result.stdout

    def test_models_show_exit_1_when_model_not_found(self, monkeypatch):
        def boom(**k):
            raise ModelNotFound("nope")

        monkeypatch.setattr("puma.models.client.show_local_model", boom)
        result = runner.invoke(app, ["models", "show", "ghost:1b"])
        assert result.exit_code == 1

    def test_models_recommended_exit_0_when_ollama_ok(self, monkeypatch):
        monkeypatch.setattr("puma.models.client.list_local_models", lambda **k: _models())
        result = runner.invoke(app, ["models", "recommended"], env=_WIDE)
        assert result.exit_code == 0
        assert "qwen2.5:3b" in result.stdout

    def test_models_recommended_exit_0_when_ollama_unreachable(self, monkeypatch):
        def boom(**k):
            raise OllamaUnreachable("down")

        monkeypatch.setattr("puma.models.client.list_local_models", boom)
        result = runner.invoke(app, ["models", "recommended"], env=_WIDE)
        # Graceful: the curated table still renders, with Local? all "—".
        assert result.exit_code == 0
        assert "qwen2.5:3b" in result.stdout

    def test_models_respects_theme(self, monkeypatch):
        seen: dict[str, str] = {}

        def cap(label):
            def _fake(theme, *a, **k):
                from rich.text import Text

                seen[label] = theme.name
                return Text("stub")

            return _fake

        monkeypatch.setattr("puma.ui.models_view.render_models_list_table", cap("list"))
        monkeypatch.setattr("puma.ui.models_view.render_model_show_panel", cap("show"))
        monkeypatch.setattr("puma.ui.models_view.render_recommended_table", cap("recommended"))
        monkeypatch.setattr("puma.models.client.list_local_models", lambda **k: _models())
        monkeypatch.setattr("puma.models.client.show_local_model", lambda **k: _models()[0])

        assert runner.invoke(app, ["--theme", "green", "models", "list"]).exit_code == 0
        assert (
            runner.invoke(app, ["--theme", "green", "models", "show", "qwen2.5:3b"]).exit_code == 0
        )
        assert runner.invoke(app, ["--theme", "green", "models", "recommended"]).exit_code == 0
        assert seen == {"list": "green", "show": "green", "recommended": "green"}


@pytest.mark.unit
class TestModelsRm:
    @pytest.fixture
    def deleted(self, monkeypatch) -> list[str]:
        names: list[str] = []
        monkeypatch.setattr("puma.models.client.list_local_models", lambda **k: _models())
        monkeypatch.setattr(
            "puma.models.client.delete_local_model", lambda endpoint, name: names.append(name)
        )
        return names

    def rm(self, *args: str, answer: str | None = None):
        return runner.invoke(app, ["models", "rm", *args], env=_WIDE, input=answer)

    def test_deletes_only_after_confirmation(self, deleted):
        assert self.rm("mistral:7b", answer="n\n").exit_code == 0
        assert deleted == []
        assert self.rm("mistral:7b", answer="y\n").exit_code == 0
        assert deleted == ["mistral:7b"]

    def test_all_except_the_kept_model(self, deleted):
        assert self.rm("--all", "--keep", "qwen2.5:3b", "--yes").exit_code == 0
        assert deleted == ["mistral:7b"]

    def test_unknown_name_deletes_nothing(self, deleted):
        assert self.rm("mistral:7b", "ghost:1b", "--yes").exit_code == 1
        assert self.rm("--all", "--keep", "ghost:1b", "--yes").exit_code == 1
        assert deleted == []

    def test_ambiguous_arguments_are_rejected(self, deleted):
        for args in ([], ["mistral:7b", "--all"], ["mistral:7b", "--keep", "qwen2.5:3b"]):
            assert self.rm(*args, "--yes").exit_code == 2
        assert deleted == []


@pytest.mark.unit
@pytest.mark.parametrize(("status", "error"), [(404, ModelNotFound), (500, OllamaUnreachable)])
def test_delete_local_model_maps_http_errors(monkeypatch, status, error):
    def fake(method, url, json, timeout):
        assert (method, url, json) == ("DELETE", "http://x/api/delete", {"name": "m:1b"})
        return httpx.Response(status, request=httpx.Request(method, url))

    monkeypatch.setattr(httpx, "request", fake)
    with pytest.raises(error):
        delete_local_model("http://x/", "m:1b")
