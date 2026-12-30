"""A run with perturbed questions is refused before anything is sent."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from puma.community.share_cli import share_results_app
from puma.storage.models import Prediction
from tests.community.test_share_cli import (  # noqa: F401
    _publishing_client,
    _store_github_token,
    cli,
    isolated_env,
    patched_session,
)


@pytest.mark.parametrize("mode", ["--dry-run", "publish"])
def test_perturbed_run_is_refused_before_anything_is_sent(
    cli: CliRunner,  # noqa: F811
    isolated_env,  # noqa: F811
    populated_db,
    mode: str,
) -> None:
    with populated_db() as session:
        original = session.query(Prediction).filter_by(run_id="run-A").first()
        session.add(
            Prediction(
                run_id="run-A",
                instance_id=original.instance_id,
                model=original.model,
                strategy=original.strategy,
                prompt_hash="p",
                raw_response="r",
                parsed_label="L1",
                latency_ms=1.0,
                perturbation="typos_5pct",
            )
        )
        session.commit()
    _store_github_token(isolated_env)
    client = _publishing_client()
    args = ["--yes", "--run-id", "run-A", "--submitter-alias", "alice_42"]
    with patch("puma.community.share_cli.CommunityGitHubClient", return_value=client):
        result = cli.invoke(share_results_app, [*args, mode] if mode == "--dry-run" else args)
    assert result.exit_code == 1, result.stdout
    text = " ".join(result.stdout.split())
    assert "1 answer(s) to perturbed questions" in text
    assert "without 'perturbations'" in text
    client.create_submission_branch.assert_not_called()
    client.open_pull_request.assert_not_called()
    assert not list(isolated_env.glob("puma-dry-run/*"))
