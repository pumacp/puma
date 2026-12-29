"""Journal of an unfinished run: every prediction is on disk as soon as it exists.

One JSON Lines file per run, ``partial/<run_id>.jsonl`` next to the database. The
database only receives the predictions of a finished run, so nothing that reads it
can take part of a run for a result. The file is deleted when the run is stored.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # Windows: two processes on the same run are not detected.
    fcntl = None  # type: ignore[assignment]

# Format 1 has no "model_start" entries: its runs did not reload the model.
FORMAT = 2


class ResumeError(ValueError):
    """The run cannot be continued without mixing different results."""


def journal_path(db_path: Path | str, run_id: str) -> Path:
    return Path(db_path).parent / "partial" / f"{run_id}.jsonl"


class RunJournal:
    """Append-only file, locked while its run is being executed."""

    def __init__(self, path: Path, mode: str) -> None:
        self.path = path
        self._file = open(path, mode, encoding="utf-8", newline="\n")  # noqa: SIM115
        self.header: dict[str, Any] = {}
        self.predictions: list[dict[str, Any]] = []
        # One entry per time that a model was reloaded before asking it anything.
        self.model_starts: list[dict[str, Any]] = []
        # One entry per execution of the run; None until its energy is known.
        self.segments: list[dict[str, Any] | None] = []
        if fcntl is not None:
            try:
                fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                self._file.close()
                raise ResumeError(f"Run {path.stem} is being executed right now.") from exc

    @classmethod
    def create(cls, path: Path, header: dict[str, Any]) -> RunJournal:
        path.parent.mkdir(parents=True, exist_ok=True)
        journal = cls(path, "x+")
        journal.header = {"format": FORMAT, **header}
        journal._write({"type": "header", **journal.header})
        return journal

    @classmethod
    def open(cls, path: Path) -> RunJournal:
        if not path.exists():
            raise ResumeError(f"Run {path.stem} has no saved progress. Start it again.")
        journal = cls(path, "r+")
        try:
            journal._load()
        except BaseException:
            journal.close()
            raise
        return journal

    def _load(self) -> None:
        text = self._file.read()
        # A write that was cut leaves a last line without its line break.
        complete = text[: text.rfind("\n") + 1]
        for line in complete.splitlines():
            try:
                entry = json.loads(line)
                kind = entry.pop("type")
            except (ValueError, KeyError, AttributeError) as exc:
                raise ResumeError(f"The saved progress in {self.path} is damaged.") from exc
            if kind == "header":
                self.header = entry
            elif kind == "prediction":
                self.predictions.append(entry)
            elif kind == "model_start":
                self.model_starts.append(entry)
            elif kind == "start":
                self.segments.append(None)
            elif kind == "stop" and self.segments:
                self.segments[-1] = entry["energy"]
        if self.header.get("format") == 1:
            raise ResumeError(
                f"Run {self.path.stem} was started by a PUMA version that did not reload the "
                "model first, so its answers cannot be mixed with new ones. Start it again."
            )
        if self.header.get("format") != FORMAT:
            raise ResumeError(f"The saved progress in {self.path} cannot be read.")
        self._file.seek(0)
        self._file.truncate(len(complete.encode()))
        self._file.seek(0, os.SEEK_END)

    def _write(self, entry: dict[str, Any]) -> None:
        self._file.write(json.dumps(entry) + "\n")
        self._file.flush()
        os.fsync(self._file.fileno())

    def start_segment(self) -> None:
        self.segments.append(None)
        self._write({"type": "start"})

    def stop_segment(self, energy: dict[str, Any] | None) -> None:
        self.segments[-1] = energy
        self._write({"type": "stop", "energy": energy})

    def add_model_start(self, entry: dict[str, Any]) -> None:
        self.model_starts.append(entry)
        self._write({"type": "model_start", **entry})

    def add_prediction(self, entry: dict[str, Any]) -> None:
        self.predictions.append(entry)
        self._write({"type": "prediction", **entry})

    def close(self) -> None:
        self._file.close()

    def discard(self) -> None:
        self.close()
        self.path.unlink(missing_ok=True)


def combined_energy(segments: list[dict[str, Any] | None]) -> dict[str, Any] | None:
    """Add up the energy of every segment, or ``None`` if any of it is unknown.

    A killed process leaves no measurement, and segments measured in different ways
    or with different grid factors cannot be added.
    """
    known = [s for s in segments if s is not None]
    if not known or len(known) < len(segments):
        return None
    first = known[0]
    how = ("tracking_mode", "country_iso_code")
    if any(s[key] != first[key] for s in known for key in how):
        return None
    return {k: first[k] if k in how else sum(s[k] for s in known) for k in first}


def unfinished_runs(db_path: Path | str, prefix: str) -> list[tuple[str, int]]:
    """Return ``(run_id, saved predictions)`` of the runs that can be continued."""
    found = []
    for path in sorted((Path(db_path).parent / "partial").glob("*.jsonl")):
        if path.stem.startswith(prefix):
            try:
                journal = RunJournal.open(path)
            except (ResumeError, OSError):
                continue  # being executed, or damaged
            found.append((path.stem, len(journal.predictions)))
            journal.close()
    return found
