"""``puma community reproduce`` — run a random sample of a submission again.

``verify-hash`` shows that the predictions are the declared ones, not that a model
produced them: the correct labels are public, so predictions can be invented. This
command asks the same model the same questions, with the same temperature and seed,
and counts how many answers coincide.

The sample is random, so a submitter cannot know which predictions will be checked.
Answers can differ slightly on other hardware or Ollama versions; that is why the
threshold is below 100 %. A few altered predictions can go unnoticed.
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import secrets
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Console

from puma.adaptation.strategies import STRATEGY_REGISTRY, get_strategy
from puma.community._community_app import community_app
from puma.community.verify_cli import _resolve_predictions_path, hash_predictions_jsonl
from puma.models.client import OllamaUnreachable, list_local_models
from puma.runtime.client import client_for_model
from puma.runtime.retry import DEFAULT_POLICY, retry_call
from puma.scenarios.base import Scenario
from puma.scenarios.estimation_tawos import EstimationTawosScenario
from puma.scenarios.prioritization_jira import PrioritizationJiraScenario
from puma.scenarios.triage_jira import TriageJiraScenario
from puma.ui.themes import get_theme

DEFAULT_SAMPLE = 20
DEFAULT_MIN_AGREEMENT = 0.9

# Names of the submission schema.
_SCENARIOS: dict[str, type[Scenario]] = {
    "triage_jira": TriageJiraScenario,
    "effort_tawos": EstimationTawosScenario,
    "prioritization_jira": PrioritizationJiraScenario,
}
_STRATEGIES = {name.replace("-", "_"): name for name in STRATEGY_REGISTRY}

_SUBMISSION_ARG = typer.Argument(..., exists=True, dir_okay=False, help="Submission JSON.")


class CannotReproduce(Exception):
    """The sample could not be run, so nothing is known about the submission."""


def _load(submission_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return the submission and its predictions, once their hash is confirmed."""
    predictions_path = _resolve_predictions_path(submission_path, None)
    if predictions_path is None:
        raise CannotReproduce(f"{submission_path.stem}.predictions.jsonl is not next to it.")
    try:
        submission = json.loads(submission_path.read_text(encoding="utf-8"))
        declared = submission["integrity"]["predictions_summary_hash"]
        if hash_predictions_jsonl(predictions_path) != declared:
            raise CannotReproduce("The predictions do not match the declared hash.")
        lines = predictions_path.read_text(encoding="utf-8").splitlines()
        return submission, [json.loads(line) for line in lines if line.strip()]
    except (ValueError, KeyError, TypeError) as exc:
        raise CannotReproduce(f"Invalid submission ({type(exc).__name__}).") from exc


def _prompts(run: dict[str, Any], sample: list[dict[str, Any]]) -> tuple[Scenario, list[str]]:
    """Rebuild the prompt of every sampled prediction and confirm it is the same one."""
    if run["scenario"] not in _SCENARIOS or run["strategy"] not in _STRATEGIES:
        raise CannotReproduce("This PUMA version does not know the scenario or the strategy.")
    scenario = _SCENARIOS[run["scenario"]]()
    strategy = get_strategy(_STRATEGIES[run["strategy"]])
    rows = {
        str(row.get("issue_key", row.get("item_id"))): row
        for row in scenario.sample(run["n_instances"], seed=run["seed"]).to_dict("records")
    }
    prompts = []
    for prediction in sample:
        row = rows.get(prediction["instance_id"])
        prompt = strategy.build_prompt(scenario, row) if row else ""
        if hashlib.sha256(prompt.encode()).hexdigest()[:16] != prediction["prompt_hash"]:
            raise CannotReproduce(
                f"The prompt of {prediction['instance_id']} is not the same here. "
                "The PUMA version or the dataset is different."
            )
        prompts.append(prompt)
    return scenario, prompts


@community_app.command(name="reproduce")
def reproduce(
    ctx: typer.Context,
    submission_path: Path = _SUBMISSION_ARG,
    sample_size: int = typer.Option(DEFAULT_SAMPLE, "--sample", min=1, help="Predictions to run."),
    sample_seed: int | None = typer.Option(
        None, "--sample-seed", help="Repeat an earlier sample. Random by default."
    ),
    min_agreement: float = typer.Option(
        DEFAULT_MIN_AGREEMENT, "--min-agreement", min=0.0, max=1.0, help="Share that must coincide."
    ),
    record: bool = typer.Option(
        False, "--record", help="Add the result to <id>.verified.json (maintainers)."
    ),
) -> None:
    """Run a random sample of a submission again and compare the answers.

    Exit code: 0 reproduced, 1 not reproduced, 2 it could not be checked.
    """
    theme = (ctx.obj or {}).get("theme") or get_theme(None)
    console = Console()
    endpoint = os.environ.get("OLLAMA_HOST", "http://localhost:11434")
    sidecar_path = submission_path.with_name(f"{submission_path.stem}.verified.json")
    seed = secrets.randbelow(2**32) if sample_seed is None else sample_seed
    try:
        if record and not sidecar_path.is_file():
            raise CannotReproduce(f"--record needs {sidecar_path.name}: verify it first.")
        submission, predictions = _load(submission_path)
        run = submission["run_metadata"]
        predictions.sort(key=lambda p: str(p["instance_id"]))
        sample = random.Random(seed).sample(predictions, min(sample_size, len(predictions)))
        scenario, prompts = _prompts(run, sample)
        digests = {model.name: model.digest for model in list_local_models(endpoint=endpoint)}
        if run["model"] not in digests:
            raise CannotReproduce(f"Pull the model first: ollama pull {run['model']}")

        client = client_for_model(run["model"], base_url=endpoint)
        matched = 0
        for prediction, prompt in zip(sample, prompts, strict=True):
            infer = partial(
                client.generate_sync,
                model=run["model"],
                prompt=prompt,
                temperature=run["temperature"],
                seed=run["seed"],
            )
            result = retry_call(infer, DEFAULT_POLICY)
            parsed = scenario.parse_response(result.response)
            answer = str(parsed) if parsed is not None else None
            matched += answer == prediction["predicted_label"]
            if answer != prediction["predicted_label"]:
                console.print(
                    f"{prediction['instance_id']}: declared {prediction['predicted_label']}, "
                    f"obtained {answer}",
                    markup=False,
                )
    except (CannotReproduce, OllamaUnreachable, RuntimeError, httpx.HTTPError, OSError) as exc:
        console.print(f"[{theme.warning}]Not checked.[/{theme.warning}] ", end="")
        console.print(str(exc), markup=False)
        raise typer.Exit(code=2) from exc

    reproduced = matched >= min_agreement * len(sample)
    style, verdict = (
        (theme.success, "reproduced") if reproduced else (theme.error, "not reproduced")
    )
    console.print(
        f"[{style}]{verdict}[/{style}]: {matched} of {len(sample)} answers coincide "
        f"(sample seed {seed})"
    )
    if reproduced and record:
        sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
        sidecar["reproduction"] = {
            "reproduced": True,
            "sampled": len(sample),
            "matched": matched,
            "sample_seed": seed,
            "model_digest": digests[run["model"]],
            "date": datetime.now(UTC).date().isoformat(),
        }
        sidecar_path.write_text(json.dumps(sidecar, indent=2) + "\n", encoding="utf-8")
        console.print(f"Recorded in {sidecar_path.name}", markup=False)
    raise typer.Exit(code=0 if reproduced else 1)
