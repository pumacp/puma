"""The commands and options that PUMA's own messages recommend must exist."""

from __future__ import annotations

import re
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.main import get_command

from puma.cli import app
from puma.orchestrator.runspec import RunSpec
from puma.sustainability import codecarbon_wrapper

REPO = Path(__file__).parents[2]


def _hints() -> list[str]:
    script = (REPO / "start_puma.sh").read_text(encoding="utf-8")
    return re.findall(r'echo "\s+puma ([^"#]+)', script)


@pytest.mark.unit
def test_start_script_only_recommends_commands_that_exist() -> None:
    hints = _hints()
    assert hints
    for hint in hints:
        command = get_command(app)
        for word in hint.split():
            if not hasattr(command, "commands"):
                break
            assert word in command.commands, f"`puma {hint.strip()}` does not exist"
            command = command.commands[word]


@pytest.mark.unit
def test_energy_warning_recommends_a_real_way_to_disable_tracking() -> None:
    with (
        patch.object(codecarbon_wrapper, "is_apple_silicon", return_value=True),
        patch.object(
            codecarbon_wrapper, "_powermetrics_available_without_sudo", return_value=False
        ),
    ):
        _, (warning,) = codecarbon_wrapper.get_tracking_mode_and_warnings()
    options = {o for p in get_command(app).commands["run"].params for o in p.opts}
    assert set(re.findall(r"--[a-z-]+", warning)) <= options
    section, field = re.search(r"`(\w+)\.(\w+): false`", warning).groups()
    assert field in RunSpec.model_fields[section].annotation.model_fields
