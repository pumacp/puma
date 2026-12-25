"""A run records the processor, Ollama version, tracking mode and country really used."""

from __future__ import annotations

import json
import sqlite3
from io import StringIO
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx

from puma.orchestrator.runner import Runner
from puma.orchestrator.runspec import RunSpec
from puma.preflight import detect

_CPUINFO = "processor\t: 0\nmodel name\t: AMD Ryzen 7 5800X 8-Core Processor\nflags\t: fpu\n"


@pytest.mark.unit
class TestCpuModel:
    def test_linux_reads_the_model_name(self):
        with (
            patch.object(detect.platform, "system", return_value="Linux"),
            patch("builtins.open", return_value=StringIO(_CPUINFO)),
        ):
            assert detect._query_cpu_model() == "AMD Ryzen 7 5800X 8-Core Processor"

    def test_macos_reads_the_brand_string(self):
        done = MagicMock(returncode=0, stdout="Apple M4 Pro\n")
        with (
            patch.object(detect.platform, "system", return_value="Darwin"),
            patch.object(detect.subprocess, "run", return_value=done),
        ):
            assert detect._query_cpu_model() == "Apple M4 Pro"

    @pytest.mark.parametrize("failure", [OSError(), FileNotFoundError()])
    def test_falls_back_to_the_platform_name(self, failure):
        with (
            patch.object(detect.platform, "system", return_value="Linux"),
            patch.object(detect.platform, "processor", return_value=""),
            patch.object(detect.platform, "machine", return_value="aarch64"),
            patch("builtins.open", side_effect=failure),
        ):
            assert detect._query_cpu_model() == "aarch64"

    def test_a_cpuinfo_without_model_name_falls_back(self):
        with (
            patch.object(detect.platform, "system", return_value="Linux"),
            patch.object(detect.platform, "processor", return_value=""),
            patch.object(detect.platform, "machine", return_value="aarch64"),
            patch("builtins.open", return_value=StringIO("processor\t: 0\n")),
        ):
            assert detect._query_cpu_model() == "aarch64"


@pytest.mark.unit
class TestOllamaVersion:
    @respx.mock
    def test_asks_the_server_that_answers_the_run(self):
        respx.get("http://puma_ollama:11434/api/version").mock(
            return_value=httpx.Response(200, json={"version": "0.21.0"})
        )
        assert detect._query_ollama_server("http://puma_ollama:11434") == "0.21.0"

    @respx.mock
    def test_an_unreachable_server_has_no_version(self):
        respx.get("http://puma_ollama:11434/api/version").mock(side_effect=httpx.ConnectError("x"))
        assert detect._query_ollama_server("http://puma_ollama:11434") is None

    @pytest.mark.parametrize(
        ("value", "url"),
        [
            (None, "http://localhost:11434"),
            ("", "http://localhost:11434"),
            ("http://puma_ollama:11434/", "http://puma_ollama:11434"),
            ("10.0.0.5:11434", "http://10.0.0.5:11434"),
        ],
    )
    def test_server_address(self, monkeypatch, value, url):
        monkeypatch.delenv("OLLAMA_HOST", raising=False)
        assert detect._ollama_url(value) == url

    def test_server_address_from_the_environment(self, monkeypatch):
        monkeypatch.setenv("OLLAMA_HOST", "http://puma_ollama:11434")
        assert detect._ollama_url(None) == "http://puma_ollama:11434"


def _run(tmp_path, *, mode: str, country: object) -> dict:
    tracker = MagicMock()
    data = tracker.return_value.final_emissions_data
    for field in (
        "energy_consumed",
        "emissions",
        "duration",
        "cpu_energy",
        "gpu_energy",
        "ram_energy",
    ):
        setattr(data, field, 0.001)
    data.country_iso_code = country
    spec = RunSpec(
        id="recorded_env",
        scenario="triage_jira",
        sample_size=2,
        models=["qwen2.5:1.5b"],
        sustainability={"codecarbon": True},
    )
    db = tmp_path / "t.db"
    with (
        patch("codecarbon.EmissionsTracker", tracker),
        patch(
            "puma.sustainability.codecarbon_wrapper.get_tracking_mode_and_warnings",
            return_value=(mode, []),
        ),
        patch("puma.preflight.detect._query_ollama_server", return_value="0.21.0") as server,
    ):
        Runner(spec, db_path=db, ollama_host="http://puma_ollama:11434", dry_run=True).run()
    assert server.call_args.args == ("http://puma_ollama:11434",)
    with sqlite3.connect(db) as con:
        version, extra = con.execute(
            "SELECT ollama_version, extra FROM profile_snapshots"
        ).fetchone()
    assert version == "0.21.0"
    return json.loads(extra)


@pytest.mark.unit
class TestRunSnapshot:
    def test_the_run_stores_how_energy_was_measured(self, tmp_path):
        extra = _run(tmp_path, mode="process", country="FRA")
        assert extra["tracking_mode"] == "process"
        assert extra["emissions_country_iso"] == "FRA"
        assert all(isinstance(v, str | int | bool) for v in extra.values())

    @pytest.mark.parametrize("country", [None, "", "fr", MagicMock()])
    def test_an_unusable_country_is_not_stored(self, tmp_path, country):
        assert "emissions_country_iso" not in _run(tmp_path, mode="machine", country=country)
