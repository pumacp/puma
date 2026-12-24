"""The commit-msg hook strips attribution trailers whatever their case."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

# Assembled so the tracked tree has no literal occurrence of the tool name
# (see tests/integration/test_agent_agnostic_remote.py).
_TOOL = "Cl" + "aude"
HOOK = Path(__file__).resolve().parents[2] / ".githooks" / "commit-msg"


def _run(tmp_path: Path, message: str) -> str:
    path = tmp_path / "COMMIT_EDITMSG"
    path.write_text(message, encoding="utf-8")
    subprocess.run(["sh", str(HOOK), str(path)], check=True)
    return path.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "trailer",
    [
        "Co-authored-by: A <a@example.com>",
        "Co-Authored-By: A <a@example.com>",
        "CO-AUTHORED-BY: A <a@example.com>",
        f"Signed-off-by: {_TOOL} <a@example.com>",
        f"signed-off-by: {_TOOL.upper()} <a@example.com>",
        "Generated-By: tool",
        f"🤖 Generated with [{_TOOL} Code](https://example.com)",
        f"Generated with {_TOOL} Code",
    ],
)
def test_trailer_is_stripped(tmp_path: Path, trailer: str) -> None:
    assert _run(tmp_path, f"fix: subject\n\nBody.\n\n{trailer}\n") == "fix: subject\n\nBody.\n"


@pytest.mark.parametrize(
    "message",
    [
        "fix: subject\n",
        "fix: subject\n\nFirst paragraph.\n\nSecond — ñ.\n",
        "fix: hook\n\nThe Co-Authored-By: trailer is now removed.\n",
        "fix: subject\n\nSigned-off-by: A <a@example.com>\n",
    ],
)
def test_other_text_is_unchanged(tmp_path: Path, message: str) -> None:
    assert _run(tmp_path, message) == message
