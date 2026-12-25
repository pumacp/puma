"""``puma db`` commands handle a missing database directory (D68)."""

from __future__ import annotations

from pathlib import Path

from typer.testing import CliRunner

from puma.cli import app


def test_migrate_creates_the_parent_directory(tmp_path: Path) -> None:
    db = tmp_path / "data" / "puma.db"
    result = CliRunner().invoke(app, ["db", "migrate", "--db", str(db)])
    assert result.exit_code == 0, result.output
    assert db.exists()


def test_downgrade_of_an_existing_database(tmp_path: Path) -> None:
    db = tmp_path / "data" / "puma.db"
    assert CliRunner().invoke(app, ["db", "migrate", "--db", str(db)]).exit_code == 0
    result = CliRunner().invoke(app, ["db", "downgrade", "base", "--db", str(db)])
    assert result.exit_code == 0, result.output


def test_downgrade_reports_a_missing_database_and_creates_nothing(tmp_path: Path) -> None:
    db = tmp_path / "data" / "puma.db"
    result = CliRunner().invoke(app, ["db", "downgrade", "base", "--db", str(db)])
    assert result.exit_code == 1
    assert "not found" in result.output
    assert not db.parent.exists()
