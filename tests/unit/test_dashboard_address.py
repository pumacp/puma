"""``puma dashboard`` listens on this machine only, unless it is told otherwise."""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from puma.cli import app


@pytest.mark.unit
@pytest.mark.parametrize(
    ("env", "args", "address"),
    [
        (None, [], "127.0.0.1"),
        ("", [], "127.0.0.1"),
        ("0.0.0.0", [], "0.0.0.0"),
        ("0.0.0.0", ["--host", "192.168.1.5"], "192.168.1.5"),
        (None, ["--host", "0.0.0.0"], "0.0.0.0"),
    ],
)
def test_dashboard_address(monkeypatch, env, args, address) -> None:
    commands: list[list[str]] = []

    def fake_run(command, **kwargs):
        commands.append(command)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.delenv("PUMA_BIND_ADDRESS", raising=False)
    if env is not None:
        monkeypatch.setenv("PUMA_BIND_ADDRESS", env)
    result = CliRunner().invoke(app, ["dashboard", *args])
    assert result.exit_code == 0, result.output
    (command,) = commands
    assert command[command.index("--server.address") + 1] == address
