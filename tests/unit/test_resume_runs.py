"""A run that is cut keeps its predictions and can be continued without repeating them."""

from __future__ import annotations

import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import yaml
from typer.testing import CliRunner

from puma.cli import app
from puma.community.integrity import compute_predictions_hash
from puma.models.client import OllamaUnreachable
from puma.orchestrator import runner as runner_module
from puma.orchestrator.journal import ResumeError, RunJournal, journal_path, unfinished_runs
from puma.orchestrator.runner import MODEL_START_PROMPT, Runner
from puma.orchestrator.runspec import RunSpec

REPO = Path(__file__).parents[2]
LABELS = ["Critical", "Major", "Minor", "Trivial", ""]
SPEC = {
    "id": "cut",
    "scenario": "triage_jira",
    "sample_size": 2,
    "models": ["a:1b", "b:1b"],
    "adaptation": {"strategy": ["zero-shot", "contextual-anchoring"]},
    "perturbations": ["typos_5pct"],
    "inference": {"logprobs": True, "top_logprobs": 2},
}
TOTAL = 2 * 2 * 2 * 2


class FakeOllama:
    """Ollama over HTTP whose answer depends only on the model and the prompt."""

    def __init__(self) -> None:
        self.version = "0.21.0"
        self.digests = {"a:1b": "a" * 64, "b:1b": "b" * 64}
        self.prompts: list[tuple[str, str]] = []
        self.log: list[tuple[str, str]] = []  # everything, with the model that receives it
        self.loaded: dict[str, str | None] = {}  # model -> first text since it was loaded
        self.state_matters = False  # the answer depends on that first text, as in Ollama
        self.unload_status = 200
        self.stays_loaded = False
        self.before_answer = lambda: None
        self.down = False  # accepts connections and closes them without an answer
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def _send(self, body: dict, status: int = 200) -> None:
                if fake.down:
                    self.close_connection = True
                    return
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                if self.path == "/api/ps":
                    self._send({"models": [{"name": n} for n in fake.loaded]})
                    return
                models = [{"name": n, "digest": d} for n, d in fake.digests.items()]
                self._send({"version": fake.version, "models": models})

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/api/show":
                    self._send({"details": {}})
                    return
                model, prompt = body["model"], body.get("prompt", "")
                if not prompt:
                    assert body["keep_alive"] == 0
                    fake.log.append(("unload", model))
                    if fake.unload_status == 200 and not fake.stays_loaded:
                        fake.loaded.pop(model, None)
                    self._send({"done_reason": "unload"}, fake.unload_status)
                    return
                fake.log.append((prompt, model))
                first = fake.loaded.setdefault(model, prompt)
                if prompt == MODEL_START_PROMPT:
                    self._send({"response": "x", "prompt_eval_count": 30, "eval_count": 1})
                    return
                fake.prompts.append((model, prompt))
                fake.before_answer()
                state = first if fake.state_matters else ""
                digest = hashlib.sha256((model + prompt + state).encode()).digest()
                label = LABELS[digest[0] % len(LABELS)]
                lp = -digest[1] / 97
                top = [{"token": label, "logprob": lp}, {"token": "Minor", "logprob": lp - 1.1}]
                self._send(
                    {
                        "response": label,
                        "prompt_eval_count": len(body["prompt"]),
                        "eval_count": 1,
                        "logprobs": [{"token": label, "logprob": lp, "top_logprobs": top}],
                    }
                )

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def ollama():
    fake = FakeOllama()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture
def new_runner(tmp_path: Path, ollama: FakeOllama):
    def make(spec: dict | None = None, **options) -> Runner:
        options.setdefault("db_path", tmp_path / "puma.db")
        return Runner(
            RunSpec(**(spec or SPEC)), ollama_host=ollama.url, quiet=True, summary=False, **options
        )

    return make


def _cut(runner: Runner, after: int, error: type[BaseException] = KeyboardInterrupt) -> str:
    """Execute ``runner`` and raise ``error`` instead of asking for one more answer."""
    ask, asked = runner._infer_one, []

    def infer_one(*args):
        if len(asked) == after:
            raise error
        asked.append(1)
        return ask(*args)

    runner._infer_one = infer_one  # type: ignore[method-assign]
    with pytest.raises(error):
        runner.run()
    return runner.run_id


def _query(db: Path, sql: str, *values) -> list[tuple]:
    with sqlite3.connect(db) as conn:
        return conn.execute(sql, values).fetchall()


def _stored(db: Path, run_id: str) -> tuple:
    """Return what a run stored, except the times, and its public hash."""
    from puma.storage.db import init_db, session_scope

    predictions = _query(
        db,
        "SELECT p.instance_id, model, strategy, perturbation, prompt_hash, raw_response, "
        "parsed_label, confidence, logprobs_json, tokens_in, tokens_out, seed, gold_label, "
        "input_text FROM predictions p JOIN instances USING (instance_id) "
        "WHERE run_id = ? ORDER BY pred_id",
        run_id,
    )
    metrics = _query(
        db,
        "SELECT metric_name, value FROM metrics WHERE run_id = ? "
        "AND metric_name NOT LIKE 'latency%' ORDER BY metric_id",
        run_id,
    )
    init_db(db)
    with session_scope() as session:
        return predictions, metrics, compute_predictions_hash(session=session, run_id=run_id)


@pytest.mark.unit
@pytest.mark.parametrize("cuts", [(0,), (7,), (TOTAL - 1,), (5, 4, 3)])
def test_continued_run_equals_a_run_without_cuts(new_runner, ollama, tmp_path, cuts) -> None:
    db = tmp_path / "puma.db"
    whole = new_runner(db_path=tmp_path / "whole" / "puma.db").run()
    expected_prompts = ollama.prompts.copy()
    ollama.prompts.clear()

    run_id = _cut(new_runner(), cuts[0])
    for after in cuts[1:]:
        _cut(new_runner(resume=run_id), after)
    assert _query(db, "SELECT status FROM runs") == [("error",)]
    assert _query(db, "SELECT count(*) FROM predictions") == [(0,)]
    summary = new_runner(resume=run_id).run()

    assert summary["run_id"] == run_id
    assert ollama.prompts == expected_prompts  # nothing is asked twice
    assert len(expected_prompts) == TOTAL
    assert _stored(db, run_id) == _stored(tmp_path / "whole" / "puma.db", whole["run_id"])
    assert _query(db, "SELECT run_id, status FROM runs") == [(run_id, "done")]
    ((extra,),) = _query(db, "SELECT extra FROM profile_snapshots")
    assert json.loads(extra)["run_segments"] == len(cuts) + 1
    assert not journal_path(db, run_id).exists()


@pytest.mark.unit
def test_killed_process_can_be_continued_from_the_cli(new_runner, ollama, tmp_path) -> None:
    whole = new_runner(db_path=tmp_path / "whole" / "puma.db").run()
    ollama.prompts.clear()
    db, spec = tmp_path / "puma.db", tmp_path / "spec.yaml"
    spec.write_text(yaml.dump(SPEC))
    command = [sys.executable, "-m", "puma.cli", "--quiet", "run", str(spec)]
    command += ["--db", str(db), "--ollama-host", ollama.url]

    def start(*options: str) -> subprocess.Popen:
        # The working directory holds what `puma` looks for; results/ is written in tmp_path.
        for name in ("alembic", "alembic.ini", "data", "config", "specs"):
            link = tmp_path / "cwd" / name
            link.parent.mkdir(exist_ok=True)
            if not link.exists():
                link.symlink_to(REPO / name)
        return subprocess.Popen(
            [*command, *options],
            cwd=tmp_path / "cwd",
            env={**os.environ, "PYTHONPATH": str(REPO / "src")},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    process = start()

    def kill_at_the_eighth() -> None:
        if len(ollama.prompts) == 8:
            process.send_signal(signal.SIGKILL)
            process.wait()

    ollama.before_answer = kill_at_the_eighth
    process.communicate(timeout=60)
    assert process.returncode == -signal.SIGKILL
    ((run_id, status),) = _query(db, "SELECT run_id, status FROM runs")
    assert status == "running"
    assert unfinished_runs(db, "cut__") == [(run_id, 7)]

    ollama.before_answer = lambda: None
    process = start("--resume", run_id)
    output, _ = process.communicate(timeout=60)
    assert process.returncode == 0, output
    assert len(ollama.prompts) == TOTAL + 1  # only the answer that was being written
    assert _stored(db, run_id) == _stored(tmp_path / "whole" / "puma.db", whole["run_id"])


@pytest.mark.unit
def test_unfinished_run_is_not_offered_to_share(new_runner, tmp_path) -> None:
    from puma.community.builder import list_shareable_runs
    from puma.community.runs_query import get_run_summary
    from puma.community.runs_query import list_shareable_runs as list_for_share_results
    from puma.storage.db import session_scope

    run_id = _cut(new_runner(), 12)
    with session_scope() as session:
        assert list_shareable_runs(session=session) == []
    assert list_for_share_results(min_predictions=0) == []
    assert get_run_summary(run_id) is None


@pytest.mark.unit
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda o: setattr(o, "version", "0.22.0"), "0.21.0 before, 0.22.0 now"),
        (lambda o: o.digests.update({"b:1b": "c" * 64}), "b:1b: bbbbbbbbbbbb before"),
    ],
)
def test_other_ollama_or_model_is_not_mixed(new_runner, ollama, tmp_path, change, message) -> None:
    run_id = _cut(new_runner(), 4)
    saved = journal_path(tmp_path / "puma.db", run_id).read_bytes()
    ollama.prompts.clear()
    change(ollama)
    with pytest.raises(ResumeError, match=message):
        new_runner(resume=run_id).run()
    assert ollama.prompts == []
    assert journal_path(tmp_path / "puma.db", run_id).read_bytes() == saved


@pytest.mark.unit
def test_unknown_digest_is_accepted(new_runner, ollama) -> None:
    run_id = _cut(new_runner(), 4)
    ollama.digests.clear()
    assert new_runner(resume=run_id).run()["n_predictions"] == TOTAL


@pytest.mark.unit
def test_other_spec_prompt_or_state_is_refused(new_runner, ollama, monkeypatch) -> None:
    from puma.scenarios.triage_jira import TriageJiraScenario

    run_id = _cut(new_runner(), 4)
    ollama.prompts.clear()
    with pytest.raises(ResumeError, match="different run-spec"):
        new_runner({**SPEC, "sample_size": 4}, resume=run_id).run()
    with pytest.raises(ResumeError, match="is not in"):
        new_runner(resume="cut__other").run()
    with pytest.raises(ResumeError, match="dry run"):
        new_runner(resume=run_id, dry_run=True).run()
    with monkeypatch.context() as patch:
        patch.setattr(TriageJiraScenario, "gold_label", lambda self, instance: "Changed")
        with pytest.raises(ResumeError, match="do not match"):
            new_runner(resume=run_id).run()
    assert ollama.prompts == []
    new_runner(resume=run_id).run()
    with pytest.raises(ResumeError, match="already finished"):
        new_runner(resume=run_id).run()


@pytest.mark.unit
def test_half_written_line_is_dropped_and_damage_is_refused(new_runner, tmp_path) -> None:
    run_id = _cut(new_runner(), 4)
    path = journal_path(tmp_path / "puma.db", run_id)
    whole = path.read_bytes()
    path.write_bytes(whole + b'{"type": "prediction", "mod')
    journal = RunJournal.open(path)
    assert len(journal.predictions) == 4
    with pytest.raises(ResumeError, match="being executed"):
        RunJournal.open(path)
    journal.close()
    assert path.read_bytes() == whole

    path.write_bytes(whole.replace(b'"type": "start"', b'"type": "sta', 1))
    with pytest.raises(ResumeError, match="damaged"):
        new_runner(resume=run_id).run()
    path.unlink()
    with pytest.raises(ResumeError, match="no saved progress"):
        new_runner(resume=run_id).run()


@pytest.mark.unit
def test_dry_run_leaves_no_journal(new_runner, tmp_path) -> None:
    summary = new_runner(dry_run=True).run()
    assert summary["n_predictions"] == TOTAL
    assert not (tmp_path / "partial").exists()


@pytest.fixture
def tracker(monkeypatch):
    """CodeCarbon that measures 1 kWh per segment."""
    import codecarbon

    from puma.sustainability import codecarbon_wrapper

    data = SimpleNamespace(
        energy_consumed=1.0,
        emissions=0.2,
        duration=10.0,
        cpu_energy=0.3,
        gpu_energy=0.6,
        ram_energy=0.1,
        country_iso_code="ESP",
    )
    fake = SimpleNamespace(start=lambda: None, stop=lambda: 0.2, final_emissions_data=data)
    monkeypatch.setattr(codecarbon, "EmissionsTracker", lambda **options: fake)
    monkeypatch.setattr(
        codecarbon_wrapper, "get_tracking_mode_and_warnings", lambda: ("machine", [])
    )
    return data


@pytest.mark.unit
def test_measured_segments_are_added(new_runner, tracker, tmp_path) -> None:
    spec = {**SPEC, "sustainability": {"codecarbon": True}}
    run_id = _cut(new_runner(spec), 4)
    new_runner(spec, resume=run_id).run()
    db = tmp_path / "puma.db"
    ((kwh, co2, duration, gpu),) = _query(
        db, "SELECT kwh, co2_kg, duration_s, gpu_energy FROM emissions"
    )
    assert (kwh, co2, duration, gpu) == pytest.approx((2.0, 0.4, 20.0, 1.2))
    ((extra,),) = _query(db, "SELECT extra FROM profile_snapshots")
    extra = json.loads(extra)
    assert extra["energy_complete"] is True
    assert (extra["tracking_mode"], extra["emissions_country_iso"]) == ("machine", "ESP")


@pytest.mark.unit
@pytest.mark.parametrize("reason", ["killed", "other grid"])
def test_unknown_energy_is_not_stored(new_runner, tracker, tmp_path, monkeypatch, reason) -> None:
    spec = {**SPEC, "sustainability": {"codecarbon": True}}
    runner = new_runner(spec)
    if reason == "killed":  # a killed process does not write its energy
        monkeypatch.setattr(runner, "_save_energy", lambda *args: None)
    run_id = _cut(runner, 4)
    if reason == "other grid":
        tracker.country_iso_code = "FRA"
    new_runner(spec, resume=run_id).run()
    db = tmp_path / "puma.db"
    assert _query(db, "SELECT count(*) FROM emissions") == [(0,)]
    ((extra,),) = _query(db, "SELECT extra FROM profile_snapshots")
    assert json.loads(extra)["energy_complete"] is False


@pytest.mark.unit
def test_cli_says_how_to_continue(ollama, tmp_path, monkeypatch) -> None:
    spec, db = tmp_path / "spec.yaml", tmp_path / "puma.db"
    spec.write_text(yaml.dump(SPEC))
    command = ["--quiet", "run", str(spec), "--db", str(db), "--ollama-host", ollama.url]

    ask = runner_module.Runner._infer_one

    def infer_one(self, *args):
        if len(ollama.prompts) == 6:
            raise KeyboardInterrupt
        return ask(self, *args)

    with monkeypatch.context() as patch:
        patch.setattr(runner_module.Runner, "_infer_one", infer_one)
        result = CliRunner().invoke(app, command)
    ((run_id,),) = _query(db, "SELECT run_id FROM runs")
    assert result.exit_code == 130
    assert "6 saved predictions" in result.output
    assert f"--resume {run_id}" in result.output

    result = CliRunner().invoke(app, [*command, "--resume", run_id])
    assert result.exit_code == 0, result.output
    assert f"Predictions: {TOTAL}" in result.output
    result = CliRunner().invoke(app, [*command, "--resume", run_id])
    assert result.exit_code == 1
    assert "already finished" in result.output


@pytest.mark.unit
@pytest.mark.parametrize("failure", ["refused", "no answer"])
def test_run_stops_when_ollama_goes_down(new_runner, ollama, tmp_path, monkeypatch, failure):
    monkeypatch.setattr("puma.runtime.retry.time.sleep", lambda s: None)
    whole = new_runner(db_path=tmp_path / "whole" / "puma.db").run()
    ollama.prompts.clear()
    db = tmp_path / "puma.db"

    def go_down() -> None:
        if failure == "refused" and len(ollama.prompts) == 6:
            ollama.server.shutdown()
            ollama.server.server_close()
        elif failure == "no answer" and len(ollama.prompts) == 7:
            ollama.down = True

    ollama.before_answer = go_down
    runner = new_runner()
    with pytest.raises(OllamaUnreachable, match="stopped answering"):
        runner.run()
    assert _query(db, "SELECT status FROM runs") == [("error",)]
    assert unfinished_runs(db, "cut__") == [(runner.run_id, 6)]

    again = FakeOllama()
    Runner(
        RunSpec(**SPEC), db_path=db, ollama_host=again.url, quiet=True, resume=runner.run_id
    ).run()
    again.server.shutdown()
    assert len(again.prompts) == TOTAL - 6
    assert _stored(db, runner.run_id) == _stored(tmp_path / "whole" / "puma.db", whole["run_id"])


@pytest.mark.unit
@pytest.mark.parametrize(
    "error",
    [
        httpx.ReadTimeout("slow"),
        RuntimeError("Ollama request failed after 3 retries"),
        httpx.RemoteProtocolError("closed"),
        ValueError("bad answer"),
    ],
)
def test_one_failed_question_does_not_stop_the_run(
    new_runner, ollama, tmp_path, monkeypatch, error
) -> None:
    runner = new_runner()
    ask, asked = runner._infer_one, []

    def infer_one(*args):
        asked.append(1)
        if len(asked) == 5:
            raise error
        return ask(*args)

    monkeypatch.setattr(runner, "_infer_one", infer_one)
    assert runner.run()["n_predictions"] == TOTAL
    db = tmp_path / "puma.db"
    assert _query(db, "SELECT status FROM runs") == [("done",)]
    ((response, label, tokens),) = _query(
        db, "SELECT raw_response, parsed_label, tokens_in FROM predictions WHERE pred_id = 5"
    )
    assert (response, label, tokens) == ("", None, 0)


@pytest.mark.unit
def test_cli_says_how_to_continue_when_ollama_goes_down(ollama, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr("puma.runtime.retry.time.sleep", lambda s: None)
    spec, db = tmp_path / "spec.yaml", tmp_path / "puma.db"
    spec.write_text(yaml.dump(SPEC))
    command = ["--quiet", "run", str(spec), "--db", str(db), "--ollama-host", ollama.url]

    def go_down() -> None:
        ollama.down = len(ollama.prompts) > 3

    ollama.before_answer = go_down
    for saved in (3, 6):  # it goes down again when the run is continued
        result = CliRunner().invoke(app, command)
        ollama.down = False
        ollama.prompts.clear()
        assert result.exit_code == 1
        assert "stopped answering" in result.output
        ((run_id,),) = _query(db, "SELECT run_id FROM runs")
        assert f"{saved} saved predictions" in result.output
        assert f"--resume {run_id}" in result.output
        command += ["--resume", run_id] if saved == 3 else []
