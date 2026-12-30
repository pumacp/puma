"""Before sharing, PUMA says when the metrics leave some answers out."""

from __future__ import annotations

from typer.testing import CliRunner

from puma.community.share_cli import share_results_app
from tests.community.test_dashboard_view import _consent_screen, wizard  # noqa: F401
from tests.community.test_share_cli import cli, isolated_env, patched_session  # noqa: F401


def test_panel_says_over_how_many_answers_the_metrics_are(
    cli: CliRunner,  # noqa: F811
    populated_db,
) -> None:
    from puma.storage.models import Prediction

    args = ["--dry-run", "--yes", "--run-id", "run-A"]
    assert "could not be read" not in cli.invoke(share_results_app, args).stdout
    with populated_db() as session:
        rows = session.query(Prediction).filter_by(run_id="run-A").all()
        for row in rows[3:]:
            row.parsed_label = None
        session.commit()
    result = cli.invoke(share_results_app, args)
    assert result.exit_code == 0, result.stdout
    assert f"over 3 of {len(rows)} answers" in " ".join(result.stdout.split())


def test_consent_screen_says_over_how_many_answers_the_metrics_are(wizard) -> None:  # noqa: F811
    from puma.storage.models import Prediction

    assert not _consent_screen(wizard).warning
    with wizard.session_scope() as session:
        rows = session.query(Prediction).filter_by(run_id="run-A").all()
        for row in rows[3:]:
            row.parsed_label = None
        session.commit()
    (warning,) = _consent_screen(wizard).warning
    assert f"over 3 of {len(rows)} answers" in warning.value
