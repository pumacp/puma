"""Steps that ``puma share-results`` and the dashboard share to send a submission.

A submission is two files: the record and the predictions behind it. Both entry
points go through this module, so neither can send one without the other.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from puma.community.github_client import CommunityGitHubClient, SubmissionPRResult
from puma.community.integrity import export_predictions_jsonl
from puma.metrics.coverage import partial_metrics_notice
from puma.storage.models import Prediction

PREDICTIONS_NOTICE = (
    "the model's predictions (instance ids, labels, confidences and prompt hashes; no issue text)"
)


def metrics_notice(session: Session, run_id: str, metrics: dict[str, Any]) -> str | None:
    """Say over how many answers of the run its metrics are, if some were left out."""
    labels = session.scalars(
        select(Prediction.parsed_label).where(
            Prediction.run_id == run_id, Prediction.perturbation.is_(None)
        )
    ).all()
    read = sum(label is not None for label in labels)
    return partial_metrics_notice(read, len(labels), metrics)


def predictions_text(session: Session, run_id: str) -> str:
    """Return the canonical predictions JSONL of a run, as a dry run writes it."""
    with tempfile.TemporaryDirectory() as folder:
        target = Path(folder) / "predictions.jsonl"
        export_predictions_jsonl(session=session, run_id=run_id, target=target)
        return target.read_text(encoding="utf-8")


def save_predictions_beside(session: Session, run_id: str, record: Path) -> tuple[Path, int]:
    """Write the predictions next to a saved record; return their path and count.

    The file hashes to the ``predictions_summary_hash`` of the record, so
    ``puma community verify-hash --predictions`` verifies it (D27).
    """
    target = record.parent / f"{record.stem}.predictions.jsonl"
    return target, export_predictions_jsonl(session=session, run_id=run_id, target=target)


def open_submission_pr(
    client: CommunityGitHubClient,
    *,
    payload: dict[str, Any],
    predictions_jsonl: str,
    title: str,
    body: str,
) -> SubmissionPRResult:
    """Put the record and its predictions on a branch of the fork and open the PR."""
    submission_id = payload["submission_id"]
    fork_owner = client.ensure_fork()
    branch = client.create_submission_branch(fork_owner=fork_owner, submission_id=submission_id)
    client.write_submission_file(
        fork_owner=fork_owner,
        branch=branch,
        submission_id=submission_id,
        payload_json=json.dumps(payload, indent=2, sort_keys=True),
        commit_message=f"data(community): add submission {submission_id}",
    )
    client.write_predictions_file(
        fork_owner=fork_owner,
        branch=branch,
        submission_id=submission_id,
        predictions_jsonl=predictions_jsonl,
        commit_message=f"data(community): add predictions of {submission_id}",
    )
    return client.open_pull_request(
        fork_owner=fork_owner,
        branch=branch,
        submission_id=submission_id,
        title=title,
        body=body,
    )


__all__ = [
    "PREDICTIONS_NOTICE",
    "metrics_notice",
    "open_submission_pr",
    "predictions_text",
    "save_predictions_beside",
]
