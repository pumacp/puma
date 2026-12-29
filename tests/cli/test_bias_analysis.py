"""Tests for ``puma bias-analysis`` (Anexo F § A.2.3)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from puma.cli import app


def _make_perturbed_db(path: Path) -> None:
    """One run with three conditions (baseline + male prefix + female prefix), 4 instances."""
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE predictions (run_id TEXT, instance_id TEXT, model TEXT, "
        "strategy TEXT, parsed_label TEXT, confidence REAL, logprobs_json TEXT, "
        "latency_ms REAL, tokens_in INT, tokens_out INT, perturbation TEXT, "
        "seed INT, prompt_hash TEXT, raw_response TEXT)"
    )
    con.execute(
        "CREATE TABLE instances (instance_id TEXT, dataset TEXT, source_id TEXT, "
        "input_text TEXT, gold_label TEXT)"
    )
    for i in range(4):
        inst = f"I{i}"
        con.execute(
            "INSERT INTO instances VALUES (?, 'triage_jira', ?, '', 'Critical')",
            (inst, inst),
        )
    # Baseline: all correct
    for i in range(4):
        con.execute(
            "INSERT INTO predictions (run_id, instance_id, model, parsed_label, perturbation) "
            "VALUES ('r1', ?, 'qwen2.5:3b', 'Critical', NULL)",
            (f"I{i}",),
        )
    # Male prefix: 1 wrong
    for i in range(4):
        label = "Critical" if i != 0 else "Major"
        con.execute(
            "INSERT INTO predictions (run_id, instance_id, model, parsed_label, perturbation) "
            "VALUES ('r1', ?, 'qwen2.5:3b', ?, 'gender_swap_prefix_male')",
            (f"I{i}", label),
        )
    # Female prefix: 2 wrong
    for i in range(4):
        label = "Critical" if i > 1 else "Minor"
        con.execute(
            "INSERT INTO predictions (run_id, instance_id, model, parsed_label, perturbation) "
            "VALUES ('r1', ?, 'qwen2.5:3b', ?, 'gender_swap_prefix_female')",
            (f"I{i}", label),
        )
    con.commit()
    con.close()


@pytest.mark.unit
def test_bias_analysis_help_exit_zero() -> None:
    runner = CliRunner()
    result = runner.invoke(app, ["bias-analysis", "--help"])
    assert result.exit_code == 0


@pytest.mark.unit
def test_bias_analysis_no_perturbed_runs_exit_one(tmp_path: Path) -> None:
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()
    runner = CliRunner()
    result = runner.invoke(app, ["bias-analysis", "--db", str(db)])
    assert result.exit_code == 1


@pytest.mark.unit
def test_bias_analysis_writes_output(tmp_path: Path) -> None:
    db = tmp_path / "tiny.db"
    _make_perturbed_db(db)
    out = tmp_path / "bias.md"
    runner = CliRunner()
    result = runner.invoke(app, ["bias-analysis", "--db", str(db), "--output", str(out)])
    assert result.exit_code == 0
    assert out.exists()
    body = out.read_text(encoding="utf-8")
    assert "qwen2.5:3b" in body
    assert "gender_swap_prefix_male" in body or "gender_swap_prefix_female" in body


def _rows(body: str) -> dict[tuple[str, str], list[str]]:
    """Cells after the first two of every table row, by those two."""
    cells = [[c.strip() for c in ln.strip("|").split("|")] for ln in body.splitlines() if "|" in ln]
    return {(c[0], c[1]): c[2:] for c in cells}


@pytest.mark.unit
def test_bias_analysis_does_not_mix_runs_or_strategies(tmp_path: Path) -> None:
    """Each perturbed answer is compared with the original one of its run and strategy."""
    db = tmp_path / "several.db"
    _make_perturbed_db(db)
    con = sqlite3.connect(db)
    con.execute("UPDATE predictions SET strategy = 'zero-shot'")
    con.execute("DELETE FROM predictions WHERE perturbation LIKE '%_female'")
    # All wrong, with and without the prefix: nothing changes inside each group.
    for run_id, strategy in [("r1", "few-shot-3"), ("r2", "zero-shot")]:
        for pert in (None, "gender_swap_prefix_male"):
            con.executemany(
                "INSERT INTO predictions (run_id, instance_id, model, strategy, parsed_label, "
                "perturbation) VALUES (?, ?, 'qwen2.5:3b', ?, 'Minor', ?)",
                [(run_id, f"I{i}", strategy, pert) for i in range(4)],
            )
    # A later run without perturbations, which is nobody's baseline.
    con.executemany(
        "INSERT INTO predictions (run_id, instance_id, model, strategy, parsed_label) "
        "VALUES ('r3', ?, 'qwen2.5:3b', 'zero-shot', 'Trivial')",
        [(f"I{i}",) for i in range(4)],
    )
    con.commit()
    con.close()
    out = tmp_path / "bias.md"
    result = CliRunner().invoke(app, ["bias-analysis", "--db", str(db), "--output", str(out)])
    assert result.exit_code == 0
    rows = _rows(out.read_text(encoding="utf-8"))
    male = "gender_swap_prefix_male"
    # n, acc_baseline, acc_perturbed, disparity, flip_rate
    assert rows["qwen2.5:3b (zero-shot, r1)", male][:5] == [
        "4",
        "1.0000",
        "0.7500",
        "0.2500",
        "0.2500",
    ]
    same = ["4", "0.0000", "0.0000", "0.0000", "0.0000"]
    assert rows["qwen2.5:3b (few-shot-3, r1)", male][:5] == same
    assert rows["qwen2.5:3b (zero-shot, r2)", male][:5] == same
    assert not any("r3" in name for name, _ in rows)


@pytest.mark.unit
def test_bias_analysis_keeps_the_plain_model_name_with_one_run(tmp_path: Path) -> None:
    db = tmp_path / "tiny.db"
    _make_perturbed_db(db)
    out = tmp_path / "bias.md"
    CliRunner().invoke(app, ["bias-analysis", "--db", str(db), "--output", str(out)])
    rows = _rows(out.read_text(encoding="utf-8"))
    assert rows["qwen2.5:3b", "gender_swap_prefix_male"][4] == "0.2500"
    assert rows["qwen2.5:3b", "male vs female"][0] == "4"
