"""A run stores the exact version of every model that answered it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.unit.test_resume_runs import _cut, _query, new_runner, ollama  # noqa: F401

A, B = "a" * 64, "b" * 64


def _digests(db: Path) -> dict[str, str]:
    ((extra,),) = _query(db, "SELECT extra FROM profile_snapshots")
    extra = json.loads(extra)
    assert all(isinstance(v, str | int | bool) for v in extra.values())
    name = "model_digest."
    return {k.removeprefix(name): v for k, v in extra.items() if k.startswith(name)}


@pytest.mark.unit
def test_digest_of_every_model_is_stored(new_runner, tmp_path) -> None:  # noqa: F811
    new_runner().run()
    assert _digests(tmp_path / "puma.db") == {"a:1b": A, "b:1b": B}


@pytest.mark.unit
def test_continued_run_keeps_them(new_runner, tmp_path) -> None:  # noqa: F811
    new_runner(resume=_cut(new_runner(), 4)).run()
    assert _digests(tmp_path / "puma.db") == {"a:1b": A, "b:1b": B}


@pytest.mark.unit
def test_digest_that_cannot_be_read_is_unknown(new_runner, ollama, tmp_path) -> None:  # noqa: F811
    del ollama.digests["b:1b"]
    new_runner().run()
    assert _digests(tmp_path / "puma.db") == {"a:1b": A, "b:1b": "unknown"}


@pytest.mark.unit
@pytest.mark.parametrize("unknown_at_the_start", [True, False])
def test_digest_missing_in_one_part_of_a_run_is_unknown(
    new_runner,  # noqa: F811
    ollama,  # noqa: F811
    tmp_path,
    unknown_at_the_start,
) -> None:
    known = dict(ollama.digests)
    if unknown_at_the_start:
        ollama.digests.clear()
    run_id = _cut(new_runner(), 4)
    ollama.digests.clear()
    if unknown_at_the_start:
        ollama.digests.update(known)
    new_runner(resume=run_id).run()
    assert _digests(tmp_path / "puma.db") == {"a:1b": "unknown", "b:1b": "unknown"}


@pytest.mark.unit
def test_dry_run_stores_none(new_runner, tmp_path) -> None:  # noqa: F811
    new_runner(dry_run=True).run()
    assert _digests(tmp_path / "puma.db") == {}
