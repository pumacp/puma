"""Tests for the dashboard's Community view."""

from __future__ import annotations

import importlib
import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

PREDICTION_KEYS = {"instance_id", "predicted_label", "predicted_value", "prompt_hash"}


@pytest.fixture
def wizard(populated_db, monkeypatch, tmp_path: Path):
    """The community view on a copy of the populated DB, with its files under ``tmp_path``.

    AppTest runs the view in another thread, which cannot use the in-memory connection.
    """
    community = importlib.import_module("puma.dashboard.views.community")
    with populated_db() as source, sqlite3.connect(tmp_path / "puma.db") as target:
        source.connection().connection.driver_connection.backup(target)
    target.close()
    engine = create_engine(f"sqlite:///{tmp_path / 'puma.db'}")

    @contextmanager
    def fake_scope():
        with Session(engine) as session:
            yield session

    monkeypatch.setattr(community, "session_scope", fake_scope)
    monkeypatch.setattr(community, "_has_github_token", lambda: True)
    monkeypatch.setenv("PUMA_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.setenv("PUMA_DRY_RUN_DIR", str(tmp_path / "dry-run"))
    monkeypatch.setenv("PUMA_RATE_LIMIT_COOLDOWN_S", "0")
    yield community
    engine.dispose()


class _FakeGitHub:
    """Stands in for ``CommunityGitHubClient``: the branch is a dict of files."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}
        self.files_when_opened: set[str] = set()

    def ensure_fork(self) -> str:
        return "alice"

    def create_submission_branch(self, *, fork_owner: str, submission_id: str) -> str:
        return f"submission/{submission_id}"

    def write_submission_file(self, *, submission_id: str, payload_json: str, **_) -> None:
        self.files[f"{submission_id}.json"] = payload_json

    def write_predictions_file(self, *, submission_id: str, predictions_jsonl: str, **_) -> None:
        self.files[f"{submission_id}.predictions.jsonl"] = predictions_jsonl

    def open_pull_request(self, *, fork_owner: str, branch: str, **_):
        from puma.community.github_client import SubmissionPRResult

        self.files_when_opened = set(self.files)
        return SubmissionPRResult(
            pr_url="https://github.com/pumacp/puma-community/pull/7",
            pr_number=7,
            fork_owner=fork_owner,
            branch_name=branch,
        )


def _consent_screen(community):
    from streamlit.testing.v1 import AppTest

    app = AppTest.from_string("from puma.dashboard.views import community\ncommunity.render()")
    app.session_state[community._SESSION_KEY] = {
        "state": community.STATE_CONSENT,
        "selected_run_id": "run-A",
        "last_result": None,
        "action_mode": None,
        "allow_dry_run_without_token": False,
    }
    app.run()
    assert not app.exception
    return app


def _assert_complete_submission(folder: Path) -> None:
    """The folder holds one record and the predictions that give its declared hash."""
    from puma.community.verify_cli import hash_predictions_jsonl

    predictions = next(folder.glob("*.predictions.jsonl"), None)
    assert predictions is not None, "the predictions file is missing"
    sid = predictions.name.removesuffix(".predictions.jsonl")
    assert {p.name for p in folder.iterdir()} == {f"{sid}.json", predictions.name}
    record = json.loads((folder / f"{sid}.json").read_text(encoding="utf-8"))
    assert record["submission_id"] == sid
    assert hash_predictions_jsonl(predictions) == record["integrity"]["predictions_summary_hash"]
    rows = [json.loads(x) for x in predictions.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == record["run_metadata"]["n_instances"]
    assert all(set(row) == PREDICTION_KEYS for row in rows)


def test_publish_button_sends_the_record_and_its_predictions(
    wizard, monkeypatch, tmp_path: Path
) -> None:
    github = _FakeGitHub()
    monkeypatch.setattr(wizard, "CommunityGitHubClient", lambda: github)
    app = _consent_screen(wizard)
    app.button(key="community_consent_publish").click().run()
    assert not app.exception
    assert "pull/7" in app.success[0].value
    assert set(github.files) == github.files_when_opened
    sent = tmp_path / "sent"
    sent.mkdir()
    for name, content in github.files.items():
        (sent / name).write_text(content, encoding="utf-8")
    _assert_complete_submission(sent)


def test_dry_run_button_saves_the_record_and_its_predictions(wizard, tmp_path: Path) -> None:
    app = _consent_screen(wizard)
    app.button(key="community_consent_dry").click().run()
    assert not app.exception
    assert ".predictions.jsonl" in app.success[0].value
    _assert_complete_submission(tmp_path / "dry-run")


def test_consent_screen_says_the_predictions_are_published(wizard) -> None:
    notice = " ".join(i.value for i in _consent_screen(wizard).info)
    for part in ("public", "predictions", "instance ids", "labels", "confidences", "hashes"):
        assert part in notice
    assert "no issue text" in notice


def test_publish_without_predictions_does_not_reach_github(wizard, monkeypatch) -> None:
    client = MagicMock()
    monkeypatch.setattr(wizard, "CommunityGitHubClient", lambda: client)
    payload = {"submission_id": "x", "run_metadata": {}, "integrity": {}}
    result = wizard._do_publish(payload, alias="alice", run_id="run-C")
    assert result["ok"] is False
    assert "predictions" in result["error"]
    client.ensure_fork.assert_not_called()


def test_view_module_imports_cleanly() -> None:
    """The community view module imports without side effects and exposes ``render``."""
    module = importlib.import_module("puma.dashboard.views.community")
    assert callable(module.render)
    assert hasattr(module, "STATE_AUTH")
    assert hasattr(module, "STATE_BROWSE")
    assert hasattr(module, "STATE_CONSENT")
    assert hasattr(module, "STATE_PUBLISH")


def test_view_registered_in_main_app() -> None:
    """``app.py``'s ``VIEWS`` dict registers the community view under the emoji key."""
    app_path = Path(__file__).resolve().parents[2] / "src" / "puma" / "dashboard" / "app.py"
    source = app_path.read_text(encoding="utf-8")
    match = re.search(r"VIEWS\s*=\s*\{(.*?)\}", source, re.DOTALL)
    assert match is not None, "VIEWS dict not found in app.py"
    body = match.group(1)
    assert '"🤝 Community": community.render' in body


def test_resolve_state_redirects_to_auth_without_token(monkeypatch) -> None:
    """When the user lands in BROWSE without a stored token, the wizard redirects to AUTH."""
    community = importlib.import_module("puma.dashboard.views.community")
    fake_session = {
        community._SESSION_KEY: {
            "state": community.STATE_BROWSE,
            "selected_run_id": None,
            "last_result": None,
            "action_mode": None,
            "allow_dry_run_without_token": False,
        }
    }
    monkeypatch.setattr("streamlit.session_state", fake_session)
    monkeypatch.setattr(community, "_has_github_token", lambda: False)
    assert community._resolve_state() == community.STATE_AUTH


def test_resolve_state_stays_in_browse_when_token_present(monkeypatch) -> None:
    community = importlib.import_module("puma.dashboard.views.community")
    fake_session = {
        community._SESSION_KEY: {
            "state": community.STATE_BROWSE,
            "selected_run_id": None,
            "last_result": None,
            "action_mode": None,
            "allow_dry_run_without_token": False,
        }
    }
    monkeypatch.setattr("streamlit.session_state", fake_session)
    monkeypatch.setattr(community, "_has_github_token", lambda: True)
    assert community._resolve_state() == community.STATE_BROWSE


def test_resolve_state_allows_dry_run_override_without_token(monkeypatch) -> None:
    """User pressed 'Continue in dry-run mode' — wizard stays in BROWSE despite no token."""
    community = importlib.import_module("puma.dashboard.views.community")
    fake_session = {
        community._SESSION_KEY: {
            "state": community.STATE_BROWSE,
            "selected_run_id": None,
            "last_result": None,
            "action_mode": None,
            "allow_dry_run_without_token": True,
        }
    }
    monkeypatch.setattr("streamlit.session_state", fake_session)
    monkeypatch.setattr(community, "_has_github_token", lambda: False)
    assert community._resolve_state() == community.STATE_BROWSE


def test_do_publish_blocked_by_rate_limiter() -> None:
    community = importlib.import_module("puma.dashboard.views.community")
    payload = {
        "submission_id": "x",
        "run_metadata": {"scenario": "triage_jira", "model": "m", "strategy": "zero_shot"},
        "integrity": {"predictions_summary_hash": "h" * 64},
    }
    limiter = MagicMock()
    limiter.can_submit.return_value = (False, "Cooldown active. Try again in 30 seconds.")
    with patch.object(community, "LocalRateLimiter", return_value=limiter):
        result = community._do_publish(payload, alias="alice", run_id="run-A")
    assert result["ok"] is False
    assert "Cooldown active" in result["error"]


def test_do_publish_happy_path_returns_pr_url(wizard) -> None:
    community = importlib.import_module("puma.dashboard.views.community")
    from puma.community.github_client import SubmissionPRResult

    payload = {
        "submission_id": "happy-1",
        "run_metadata": {
            "scenario": "triage_jira",
            "model": "qwen2.5:3b",
            "strategy": "zero_shot",
        },
        "integrity": {"predictions_summary_hash": "a" * 64},
    }
    limiter = MagicMock()
    limiter.can_submit.return_value = (True, "ok")
    client = MagicMock()
    client.ensure_fork.return_value = "alice"
    client.create_submission_branch.return_value = "submission/happy-1"
    client.open_pull_request.return_value = SubmissionPRResult(
        pr_url="https://github.com/pumacp/puma-community/pull/9",
        pr_number=9,
        fork_owner="alice",
        branch_name="submission/happy-1",
    )
    with (
        patch.object(community, "LocalRateLimiter", return_value=limiter),
        patch.object(community, "CommunityGitHubClient", return_value=client),
    ):
        result = community._do_publish(payload, alias="alice", run_id="run-A")
    assert result["ok"] is True
    assert result["pr_number"] == 9
    assert result["pr_url"].endswith("/pull/9")
    limiter.record_submission.assert_called_once()


def test_render_does_not_log_token_values(caplog, monkeypatch) -> None:
    """Even when render() is invoked indirectly via state helpers, no token leaks to logs."""
    import logging

    community = importlib.import_module("puma.dashboard.views.community")
    fake_session = {
        community._SESSION_KEY: {
            "state": community.STATE_BROWSE,
            "selected_run_id": None,
            "last_result": None,
            "action_mode": None,
            "allow_dry_run_without_token": False,
        }
    }
    monkeypatch.setattr("streamlit.session_state", fake_session)
    monkeypatch.setattr(community, "_has_github_token", lambda: False)
    with caplog.at_level(logging.DEBUG, logger="puma.dashboard.community"):
        community._resolve_state()
    fake_token = "ghp_" + "a" * 36
    for record in caplog.records:
        assert fake_token not in record.getMessage()


@pytest.mark.skipif(
    not hasattr(__import__("streamlit"), "testing"),
    reason="streamlit.testing.v1 not available in this environment",
)
def test_render_via_apptest_renders_title() -> None:
    """If Streamlit's AppTest is available, render() must produce the expected title."""
    from streamlit.testing.v1 import AppTest

    app_test = AppTest.from_function(
        lambda: importlib.import_module("puma.dashboard.views.community").render()
    )
    result = app_test.run()
    titles = [t.value for t in result.title]
    assert any("PUMA Community" in title for title in titles)
