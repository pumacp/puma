"""Every model is reloaded and given a fixed text before it is asked anything."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from puma.orchestrator.journal import ResumeError, journal_path, unfinished_runs
from puma.orchestrator.runner import MODEL_START_PROMPT
from puma.runtime.client import OllamaClient
from tests.unit.test_resume_runs import (  # noqa: F401
    SPEC,
    TOTAL,
    _cut,
    _query,
    _stored,
    new_runner,
    ollama,
    tracker,
)

START_A, START_B = [[("unload", model), (MODEL_START_PROMPT, model)] for model in ("a:1b", "b:1b")]


def _extra(db: Path) -> dict:
    ((extra,),) = _query(db, "SELECT extra FROM profile_snapshots")
    return json.loads(extra)


@pytest.mark.unit
def test_answers_do_not_depend_on_what_was_loaded(new_runner, ollama, tmp_path) -> None:  # noqa: F811
    ollama.state_matters = True
    cold = new_runner(db_path=tmp_path / "cold" / "puma.db").run()
    ollama.loaded = {"a:1b": "something else", "b:1b": "another text"}
    warm = new_runner(db_path=tmp_path / "warm" / "puma.db").run()
    assert _stored(tmp_path / "cold" / "puma.db", cold["run_id"]) == _stored(
        tmp_path / "warm" / "puma.db", warm["run_id"]
    )


@pytest.mark.unit
@pytest.mark.parametrize("cut", [0, 5, TOTAL // 2, TOTAL - 1])
def test_continued_run_does_not_mix_states(new_runner, ollama, tmp_path, cut) -> None:  # noqa: F811
    ollama.state_matters = True
    whole = new_runner(db_path=tmp_path / "whole" / "puma.db").run()
    run_id = _cut(new_runner(), cut)
    ollama.loaded = {"a:1b": "something else", "b:1b": "another text"}
    new_runner(resume=run_id).run()
    assert _stored(tmp_path / "puma.db", run_id) == _stored(
        tmp_path / "whole" / "puma.db", whole["run_id"]
    )


@pytest.mark.unit
def test_only_the_measured_model_is_reloaded_just_before_it(new_runner, ollama) -> None:  # noqa: F811
    ollama.loaded = {"other:7b": "x"}
    run_id = _cut(new_runner(), TOTAL // 2 + 1)
    half = TOTAL // 2
    assert ollama.log[:2] == START_A
    assert ollama.log[2 + half : 4 + half] == START_B
    assert len(ollama.log) == 4 + half + 1
    assert "other:7b" in ollama.loaded

    ollama.log.clear()
    new_runner(resume=run_id).run()
    assert ollama.log[:2] == START_B  # "a:1b" had already finished
    assert START_A[0] not in ollama.log


@pytest.mark.unit
def test_start_is_stored_apart_from_the_predictions(
    new_runner,  # noqa: F811
    ollama,  # noqa: F811
    tracker,  # noqa: F811
    tmp_path,
) -> None:
    spec = {**SPEC, "sustainability": {"codecarbon": True}}
    run_id = _cut(new_runner(spec), 3)
    assert new_runner(spec, resume=run_id).run()["n_predictions"] == TOTAL
    extra = _extra(tmp_path / "puma.db")
    assert extra["model_start"] == "fixed-v1"
    assert extra["model_start_count"] == 3  # "a:1b" twice
    assert (extra["model_start_tokens_in"], extra["model_start_tokens_out"]) == (90, 3)
    assert extra["model_start_ms"] >= 0
    assert extra["model_start_in_energy"] is True
    assert all(isinstance(v, str | int | bool) for v in extra.values())


@pytest.mark.unit
@pytest.mark.parametrize("reason", ["refused", "in use"])
def test_run_goes_on_when_the_model_cannot_be_reloaded(
    new_runner,  # noqa: F811
    ollama,  # noqa: F811
    tmp_path,
    monkeypatch,
    capsys,
    reason,
) -> None:
    ollama.loaded = {"a:1b": "x", "b:1b": "x"}
    if reason == "refused":
        ollama.unload_status = 403
    else:
        ollama.stays_loaded = True
        monkeypatch.setattr(OllamaClient.unload, "__defaults__", (0.0,))
    assert new_runner().run()["n_predictions"] == TOTAL
    extra = _extra(tmp_path / "puma.db")
    assert extra["model_start"] == "uncontrolled"
    assert "model_start_in_energy" not in extra
    assert "run.model_not_reloaded" in capsys.readouterr().out


@pytest.mark.unit
def test_run_started_without_a_reload_is_not_continued(new_runner, ollama, tmp_path) -> None:  # noqa: F811
    run_id = _cut(new_runner(), 4)
    path = journal_path(tmp_path / "puma.db", run_id)
    lines = [json.loads(line) for line in path.read_text().splitlines()]
    lines[0]["format"] = 1
    old = "".join(json.dumps(e) + "\n" for e in lines if e["type"] != "model_start")
    path.write_text(old)
    ollama.log.clear()
    with pytest.raises(ResumeError, match="did not reload the model"):
        new_runner(resume=run_id).run()
    assert ollama.log == []
    assert path.read_text() == old
    assert unfinished_runs(tmp_path / "puma.db", "cut__") == []


@pytest.mark.unit
def test_dry_run_does_not_touch_ollama(new_runner, ollama, tmp_path) -> None:  # noqa: F811
    new_runner(dry_run=True).run()
    assert ollama.log == []
    assert "model_start" not in _extra(tmp_path / "puma.db")


@pytest.mark.unit
@pytest.mark.parametrize(
    ("asked", "listed"),
    [
        ("qwen2.5:3b", "qwen2.5:3b"),
        ("library/qwen2.5:3b", "qwen2.5:3b"),
        ("Mistral", "mistral:latest"),
        ("hf.co/some/model", "hf.co/some/model:latest"),
    ],
)
def test_loaded_model_is_found_under_other_spellings(ollama, asked, listed) -> None:  # noqa: F811
    ollama.loaded = {listed: "x"}
    ollama.stays_loaded = True
    with pytest.raises(TimeoutError, match="still loaded"):
        OllamaClient(ollama.url).unload(asked, wait_s=0)


@pytest.mark.unit
def test_unload_reports_a_refusal(ollama) -> None:  # noqa: F811
    ollama.unload_status = 403
    with pytest.raises(httpx.HTTPStatusError):
        OllamaClient(ollama.url).unload("a:1b")
