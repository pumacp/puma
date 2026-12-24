"""``puma db`` commands create the directory of the database (D68)."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from puma.cli import app


@pytest.mark.parametrize("command", ["migrate", "downgrade"])
def test_missing_parent_directory_is_created(tmp_path: Path, command: str) -> None:
    db = tmp_path / "data" / "puma.db"
    if command == "downgrade":
        assert CliRunner().invoke(app, ["db", "migrate", "--db", str(db)]).exit_code == 0
        args = ["db", "downgrade", "base", "--db", str(db)]
    else:
        args = ["db", "migrate", "--db", str(db)]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert db.exists()


def test_downgrade_with_missing_directory_does_not_hit_sqlite_error(tmp_path: Path) -> None:
    db = tmp_path / "data" / "puma.db"
    result = CliRunner().invoke(app, ["db", "downgrade", "base", "--db", str(db)])
    assert result.exit_code == 0, result.output
