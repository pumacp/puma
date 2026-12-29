"""Runner: orchestrates dataset → prompt → inference → parse → persist → metrics."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import structlog

from puma.orchestrator.journal import ResumeError, RunJournal, combined_energy, journal_path
from puma.orchestrator.runspec import RunSpec
from puma.runtime.retry import DEFAULT_POLICY, RetryPolicy, retry_call

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from puma.runtime.client import GenerationResult, OllamaClient
    from puma.scenarios.base import Scenario
    from puma.ui.themes import Theme

logger = structlog.get_logger(__name__)

RESULTS_ROOT = Path("results")

# Some answers depend on the first text that Ollama receives after loading a model, so
# every model is reloaded and given this one. Any change here can change the answers:
# change MODEL_START too, which is stored with the run.
MODEL_START_PROMPT = "ok"
MODEL_START = "fixed-v1"


class Runner:
    """Execute a RunSpec end-to-end and persist results to SQLite + results/<run_id>/."""

    def __init__(
        self,
        spec: RunSpec,
        *,
        db_path: Path | str = "data/puma.db",
        ollama_host: str = "http://localhost:11434",
        dry_run: bool = False,
        theme: Theme | None = None,
        quiet: bool = False,
        summary: bool = True,
        retry_policy: RetryPolicy | None = None,
        resume: str | None = None,
    ) -> None:
        self.spec = spec
        self.db_path = Path(db_path)
        self.ollama_host = ollama_host
        self.dry_run = dry_run
        # Display-only: theme/quiet/summary style the progress bar and the
        # end-of-run summary; they never affect the data path. theme=None
        # resolves to the default at run time.
        self._theme = theme
        self.quiet = quiet
        self.summary = summary
        # Bounded, deterministic retry for transient inference failures only.
        # Defaults never fire in a healthy environment, so baselines are
        # unaffected; see puma.runtime.retry.
        self._retry_policy = retry_policy if retry_policy is not None else DEFAULT_POLICY
        self.resume = resume
        self.run_id = resume or f"{spec.id}__{spec.spec_hash()}__{_ts()}"
        # Unfinished predictions on disk; a dry run has nothing worth keeping.
        self._journal: RunJournal | None = None

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        """Execute the full run, or the rest of it. Returns a summary dict."""
        try:
            return self._run()
        finally:
            if self._journal is not None:
                self._journal.close()

    def _run(self) -> dict[str, Any]:
        from puma.storage.db import init_db, session_scope
        from puma.storage.models import Emission, Metric, Run

        init_db(self.db_path)
        if self.resume is not None:
            self._open_saved_progress()

        results_dir = RESULTS_ROOT / self.run_id
        results_dir.mkdir(parents=True, exist_ok=True)

        _save_frozen_spec(self.spec, results_dir)

        logger.info("run.start", run_id=self.run_id, spec_hash=self.spec.spec_hash())

        resolved_profile = _resolve_run_profile(self.spec)
        with session_scope() as db:
            unfinished = db.get(Run, self.run_id) if self.resume is not None else None
            if unfinished is not None:
                unfinished.status = "running"
                unfinished.finished_at = None
            else:
                db.add(
                    Run(
                        run_id=self.run_id,
                        spec_hash=self.spec.spec_hash(),
                        spec_yaml=json.dumps(self.spec.model_dump(), default=str),
                        profile=resolved_profile,
                        started_at=datetime.now(UTC),
                        status="running",
                    )
                )
        if not self.dry_run and self._journal is None:
            self._journal = RunJournal.create(
                journal_path(self.db_path, self.run_id), self._environment()
            )
        if self._journal is not None:
            self._journal.start_segment()

        # Start CodeCarbon tracker if requested. Lazy import keeps the
        # codecarbon dependency out of the hot path when sustainability
        # tracking is disabled. tracking_mode='machine' captures whole-host
        # energy; with PUMA's split-container architecture the GPU work
        # happens in puma_ollama and would not show up under 'process'.
        # On macOS Mode B without passwordless powermetrics, the helper
        # downgrades to 'process' and emits a warning (v2.6.0).
        tracker = None
        tracking_mode: str | None = None
        if self.spec.sustainability.codecarbon:
            from codecarbon import EmissionsTracker

            from puma.sustainability.codecarbon_wrapper import (
                get_tracking_mode_and_warnings,
            )

            tracking_mode, warnings = get_tracking_mode_and_warnings()
            for w in warnings:
                logger.warning("codecarbon.tracking_mode_fallback", reason=w)
            tracker = EmissionsTracker(
                project_name=self.run_id,
                tracking_mode=tracking_mode,
                save_to_file=False,
                log_level="error",
                allow_multiple_runs=True,
            )
            tracker.start()

        predictions: list[dict[str, Any]] = []
        start_wall = time.time()

        try:
            predictions = self._execute_inferences(results_dir)
        except (Exception, KeyboardInterrupt) as exc:
            logger.error("run.error", run_id=self.run_id, error=str(exc) or type(exc).__name__)
            with session_scope() as db:
                r = db.get(Run, self.run_id)
                if r:
                    r.status = "error"
                    r.finished_at = datetime.now(UTC)
            if tracker is not None:
                try:
                    tracker.stop()
                except Exception as stop_exc:
                    logger.warning(
                        "codecarbon.stop_failed", run_id=self.run_id, error=str(stop_exc)
                    )
                else:
                    self._save_energy(tracker.final_emissions_data, tracking_mode)
            raise

        # Stop tracker on the happy path and capture emissions data for
        # persistence in the same atomic session_scope as the metrics below.
        emissions_data: Any = None
        if tracker is not None:
            try:
                tracker.stop()
                emissions_data = tracker.final_emissions_data
            except Exception as exc:
                logger.warning("codecarbon.stop_failed", run_id=self.run_id, error=str(exc))

        measurement: dict[str, Any] = {}
        if self._journal is not None:
            measurement |= _describe_digests(self._journal.header["digests"])
            self._save_energy(emissions_data, tracking_mode)
            segments = self._journal.segments
            if len(segments) > 1:
                measurement["run_segments"] = len(segments)
                if tracker is not None:
                    # Without the energy of every segment there is no total to store.
                    total = combined_energy(segments)
                    emissions_data = SimpleNamespace(**total) if total else None
                    measurement["energy_complete"] = total is not None
        measurement |= _describe_measurement(tracking_mode, emissions_data)
        if self._journal is not None:
            measurement |= _describe_model_starts(
                self._journal.model_starts, in_energy=emissions_data is not None
            )

        duration_s = time.time() - start_wall
        metrics = self._compute_metrics(predictions)
        self._persist_metrics(metrics, results_dir)

        # One transaction: a cut leaves either the whole run stored or none of it.
        with session_scope() as db:
            self._add_predictions(db, predictions)
            r = db.get(Run, self.run_id)
            if r:
                r.status = "done"
                r.finished_at = datetime.now(UTC)
            for metric_name, value in _flatten_metrics(metrics):
                db.add(
                    Metric(
                        run_id=self.run_id,
                        scope="global",
                        metric_name=metric_name,
                        value=float(value),
                    )
                )
            if emissions_data is not None:
                db.add(
                    Emission(
                        run_id=self.run_id,
                        kwh=float(emissions_data.energy_consumed),
                        co2_kg=float(emissions_data.emissions),
                        duration_s=float(emissions_data.duration),
                        cpu_energy=float(emissions_data.cpu_energy),
                        gpu_energy=float(emissions_data.gpu_energy),
                        ram_energy=float(emissions_data.ram_energy),
                        recorded_at=datetime.now(UTC),
                    )
                )
            _add_profile_snapshot(
                db,
                self.run_id,
                ollama_host=self.ollama_host,
                measurement=measurement,
            )

        _save_metrics_json(metrics, results_dir)
        if self._journal is not None:
            self._journal.discard()
        logger.info(
            "run.end",
            run_id=self.run_id,
            duration_s=round(duration_s, 1),
            n_predictions=len(predictions),
        )
        if self.summary:
            self._emit_summary(
                predictions=predictions,
                metrics=metrics,
                profile=resolved_profile,
                duration_s=duration_s,
                emissions_data=emissions_data,
            )
        return {
            "run_id": self.run_id,
            "metrics": metrics,
            "n_predictions": len(predictions),
            "request_errors": [p["request_error"] for p in predictions if p.get("request_error")],
        }

    def _emit_summary(
        self,
        *,
        predictions: list[dict[str, Any]],
        metrics: dict[str, Any],
        profile: str | None,
        duration_s: float,
        emissions_data: Any,
    ) -> None:
        """Render the themed end-of-run summary to stderr (terminal only).

        Read-only and defensive: auto-suppressed on a non-terminal stderr
        (mirrors progress), and any rendering failure is logged at debug rather
        than failing an otherwise-successful run.
        """
        from rich.console import Console

        from puma.ui.summary import print_run_summary
        from puma.ui.themes import get_theme

        console = Console(stderr=True)
        if not console.is_terminal:
            return
        try:
            theme = self._theme if self._theme is not None else get_theme(None)
            succeeded = sum(1 for p in predictions if p.get("parsed_label") is not None)
            flat = dict(_flatten_metrics(metrics))
            metric_name = next(
                (m for m in self.spec.metrics if m in flat),
                next(iter(flat), "metric"),
            )
            emissions_g = float(emissions_data.emissions) * 1000.0 if emissions_data else None
            print_run_summary(
                console,
                theme,
                run_id=self.run_id,
                task=self.spec.scenario,
                model=", ".join(self.spec.models),
                profile=profile or "—",
                samples_total=len(predictions),
                samples_succeeded=succeeded,
                samples_failed=len(predictions) - succeeded,
                primary_metric_name=metric_name,
                primary_metric_value=float(flat.get(metric_name, float("nan"))),
                runtime_seconds=duration_s,
                emissions_g_co2=emissions_g,
                predictions_path=None,
            )
        except Exception as exc:
            # A display nicety must never fail an otherwise-successful run.
            logger.debug("run.summary_failed", run_id=self.run_id, error=str(exc))

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _environment(self) -> dict[str, Any]:
        """Describe what must not change between two segments of a run."""
        from puma.models.client import OllamaUnreachable, list_local_models
        from puma.preflight.detect import detect_capabilities

        caps = detect_capabilities(ollama_host=self.ollama_host)
        try:
            installed = {m.name: m.digest for m in list_local_models(self.ollama_host)}
        except OllamaUnreachable:
            installed = {}
        return {
            "ollama_version": caps.ollama_version,
            "gpu": caps.gpu_name,
            "cpu": caps.cpu_model,
            "puma_version": _resolve_runner_puma_version(),
            "digests": {
                m: installed.get(m) or installed.get(f"{m}:latest") or None
                for m in self.spec.models
            },
        }

    def _open_saved_progress(self) -> None:
        """Open the journal of the run to continue; raise ``ResumeError`` if it cannot be."""
        from puma.storage.db import session_scope
        from puma.storage.models import Run

        if self.dry_run:
            raise ResumeError("A dry run cannot continue another run.")
        with session_scope() as db:
            run = db.get(Run, self.run_id)
            if run is None:
                raise ResumeError(f"Run {self.run_id} is not in {self.db_path}.")
            if run.status == "done":
                raise ResumeError(f"Run {self.run_id} is already finished.")
            if run.spec_hash != self.spec.spec_hash():
                raise ResumeError(f"Run {self.run_id} was started with a different run-spec.")

        self._journal = RunJournal.open(journal_path(self.db_path, self.run_id))
        before, now = self._journal.header, self._environment()
        changed = [
            f"{name}: {before.get(name)} before, {now[name]} now"
            for name in ("ollama_version", "gpu", "cpu", "puma_version")
            if before.get(name) != now[name]
        ]
        for model, digest in now["digests"].items():
            saved = before["digests"].get(model)
            if saved is None or digest is None:
                before["digests"][model] = None  # nothing proves that it is the same model
                logger.warning("run.resume_digest_unknown", run_id=self.run_id, model=model)
            elif saved != digest:
                changed.append(f"{model}: {saved[:12]} before, {digest[:12]} now")
        if changed:
            raise ResumeError(
                "The run cannot be continued because something changed since it started. "
                "Start it again.\n" + "\n".join(changed)
            )
        logger.info(
            "run.resume", run_id=self.run_id, saved_predictions=len(self._journal.predictions)
        )

    def _save_energy(self, emissions_data: Any, tracking_mode: str | None) -> None:
        """Write the energy of this segment to the journal, if it was measured."""
        if self._journal is None or emissions_data is None:
            return
        names = (
            "energy_consumed",
            "emissions",
            "duration",
            "cpu_energy",
            "gpu_energy",
            "ram_energy",
        )
        self._journal.stop_segment(
            {name: float(getattr(emissions_data, name)) for name in names}
            | {
                "tracking_mode": tracking_mode,
                "country_iso_code": getattr(emissions_data, "country_iso_code", None),
            }
        )

    def _infer_one(self, client: OllamaClient, model: str, prompt: str) -> GenerationResult:
        """Run one inference call with bounded, deterministic retry.

        Retries only transient failures (see ``puma.runtime.retry``); a call
        that succeeds is never retried. ``model``/``prompt``/``client`` are
        method parameters here (not loop variables), so the retry closures are
        safe and carry no per-iteration aliasing. The transient-error recovery
        is the only new behavior; output on success is unchanged.
        """
        return retry_call(
            lambda: client.generate_sync(
                model=model,
                prompt=prompt,
                temperature=self.spec.inference.temperature,
                seed=self.spec.inference.seed,
                max_tokens=self.spec.inference.max_tokens,
                logprobs=self.spec.inference.logprobs,
                top_logprobs=self.spec.inference.top_logprobs,
            ),
            self._retry_policy,
            on_retry=lambda n, e: logger.warning(
                "inference.retry",
                model=model,
                attempt=n,
                error=f"{type(e).__name__}: {e}",
            ),
        )

    def _start_model(self, client: OllamaClient, model: str) -> None:
        """Reload ``model`` and send it a fixed text, so that every run starts alike.

        The text is not a prediction and does not count in the latency. Its time and
        tokens are stored with the run, and its energy is part of the total. When the
        model cannot be reloaded the run goes on, and is stored as ``uncontrolled``.
        """
        t0 = time.time()
        problem: Exception | None = None
        tokens_in = tokens_out = 0
        try:
            client.unload(model)
        except Exception as exc:
            self._stop_if_ollama_is_down(exc)
            problem = exc
        try:
            result = retry_call(
                lambda: client.generate_sync(
                    model=model,
                    prompt=MODEL_START_PROMPT,
                    temperature=0.0,
                    seed=self.spec.inference.seed,
                    max_tokens=1,
                ),
                self._retry_policy,
            )
            tokens_in, tokens_out = result.prompt_eval_count, result.eval_count
        except Exception as exc:
            self._stop_if_ollama_is_down(exc)
            problem = problem or exc
        if problem is not None:
            logger.warning(
                "run.model_not_reloaded",
                model=model,
                error=f"{type(problem).__name__}: {problem}",
                effect="some answers may differ from those of other runs",
            )
        if self._journal is not None:
            self._journal.add_model_start(
                {
                    "model": model,
                    "reloaded": problem is None,
                    "ms": round((time.time() - t0) * 1000),
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                }
            )

    def _stop_if_ollama_is_down(self, exc: Exception) -> None:
        """Raise ``OllamaUnreachable`` if a question failed because the server is down.

        The rest of the questions would fail too, and be stored as empty answers. When
        the server still answers, only that question failed and the run goes on.
        """
        import httpx

        from puma.models.client import OllamaUnreachable, list_local_models

        try:
            if isinstance(exc, httpx.ConnectError):
                raise OllamaUnreachable from exc
            list_local_models(self.ollama_host, timeout_s=10.0)
        except OllamaUnreachable:
            raise OllamaUnreachable(
                f"Ollama stopped answering at {self.ollama_host}, so the run was stopped."
            ) from exc

    def _predict(
        self, client: OllamaClient, scenario: Scenario, model: str, prompt: str
    ) -> dict[str, Any]:
        """Ask the model once and parse its answer."""
        request_error: str | None = None
        if self.dry_run:
            raw_response = "[dry-run]"
            latency_ms = 0.0
            tokens_in = tokens_out = 0
            logprobs_raw: list[Any] = []
        else:
            t0 = time.time()
            try:
                # Transient inference failures are retried
                # inside _infer_one (deterministic, bounded); a
                # call that succeeds is never retried, so output
                # is unchanged in a healthy environment.
                result = self._infer_one(client, model, prompt)
                raw_response = result.response
                latency_ms = (time.time() - t0) * 1000
                tokens_in = result.prompt_eval_count
                tokens_out = result.eval_count
                logprobs_raw = result.logprobs
            except Exception as exc:
                self._stop_if_ollama_is_down(exc)
                logger.warning(
                    "inference.error",
                    model=model,
                    attempts=self._retry_policy.max_attempts,
                    error=str(exc),
                )
                request_error = str(exc) or type(exc).__name__
                raw_response = ""
                latency_ms = (time.time() - t0) * 1000
                tokens_in = tokens_out = 0
                logprobs_raw = []

        parsed = scenario.parse_response(raw_response)
        parsed_label = str(parsed) if parsed is not None else None

        confidence: float | None = None
        logprobs_json: str | None = None
        if logprobs_raw and parsed_label is not None:
            label_tokens = _scenario_label_tokens(self.spec.scenario)
            if label_tokens is not None:
                from puma.metrics.calibration import (
                    class_confidence_from_logprobs,
                )

                probs = class_confidence_from_logprobs(logprobs_raw, label_tokens)
                if parsed_label in probs:
                    confidence = float(probs[parsed_label])
            logprobs_json = json.dumps(_logprobs_to_jsonable(logprobs_raw))

        return {
            "raw_response": raw_response,
            "parsed_label": parsed_label,
            "confidence": confidence,
            "logprobs_json": logprobs_json,
            "latency_ms": latency_ms,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "request_error": request_error,
        }

    def _execute_inferences(self, results_dir: Path) -> list[dict[str, Any]]:
        from puma.adaptation.strategies import get_strategy
        from puma.runtime.cache import InferenceCache
        from puma.runtime.client import client_for_model
        from puma.scenarios.estimation_tawos import EstimationTawosScenario
        from puma.scenarios.prioritization_jira import PrioritizationJiraScenario
        from puma.scenarios.triage_jira import TriageJiraScenario
        from puma.ui.progress import make_progress
        from puma.ui.themes import get_theme

        scenario_map: dict[str, Callable[[], Scenario]] = {
            "triage_jira": TriageJiraScenario,
            "estimation_tawos": EstimationTawosScenario,
            "prioritization_jira": PrioritizationJiraScenario,
        }
        scenario = scenario_map[self.spec.scenario]()

        # A dataset that cannot be loaded must fail the run: run() records it as
        # "error". An empty sample would otherwise be reported as "done".
        df = scenario.sample(self.spec.sample_size, seed=self.spec.inference.seed)
        if df.empty:
            raise ValueError(f"The {self.spec.scenario} dataset has no instances to run")

        InferenceCache(db_path=Path("data/cache/inferences.db"))

        perturb_fns = _build_perturbation_fns(self.spec.perturbations, self.spec.inference.seed)

        all_predictions: list[dict[str, Any]] = []
        saved = list(self._journal.predictions) if self._journal is not None else []
        rows = df.to_dict("records")
        total_tasks = len(rows) * len(self.spec.models) * len(self.spec.adaptation.strategy)

        theme = self._theme if self._theme is not None else get_theme(None)
        with make_progress(theme, enabled=not self.quiet) as progress:
            task_id = progress.add_task(self.run_id, total=total_tasks)

            for model in self.spec.models:
                client = client_for_model(model, base_url=self.ollama_host)
                started = self.dry_run
                for strategy_name in self.spec.adaptation.strategy:
                    strategy = get_strategy(strategy_name)
                    for row in rows:
                        instance = dict(row)
                        gold = str(scenario.gold_label(instance))
                        instance_id = scenario.instance_id(instance)

                        for perturb_name, perturb_fn in [
                            ("original", None),
                            *perturb_fns.items(),
                        ]:
                            perturbed = _apply_perturbation(instance, perturb_fn)
                            prompt = strategy.build_prompt(scenario, perturbed)
                            prompt_hash = hashlib.sha256(prompt.encode()).hexdigest()[:16]

                            position = {
                                "model": model,
                                "strategy": strategy_name,
                                "instance_id": instance_id,
                                "gold_label": gold,
                                "perturbation": perturb_name
                                if perturb_name != "original"
                                else None,
                                "prompt_hash": prompt_hash,
                            }
                            if len(all_predictions) < len(saved):
                                entry = saved[len(all_predictions)]
                                if any(entry[k] != v for k, v in position.items()):
                                    raise ResumeError(
                                        "The saved predictions do not match the prompts that "
                                        "this version and dataset produce. Start the run again."
                                    )
                                output = {k: v for k, v in entry.items() if k not in position}
                            else:
                                if not started:
                                    self._start_model(client, model)
                                    started = True
                                output = self._predict(client, scenario, model, prompt)
                                if self._journal is not None:
                                    self._journal.add_prediction(position | output)

                            all_predictions.append(
                                {
                                    "run_id": self.run_id,
                                    "source_id": scenario.source_id(instance),
                                    "input_text": scenario.input_text(instance),
                                    "seed": self.spec.inference.seed,
                                    **position,
                                    **output,
                                }
                            )

                        progress.advance(task_id)

        return all_predictions

    def _compute_metrics(self, predictions: list[dict[str, Any]]) -> dict[str, Any]:
        from puma.metrics.accuracy import classification_metrics, regression_metrics
        from puma.metrics.efficiency import percentiles

        if not predictions:
            return {}

        orig = [p for p in predictions if p["perturbation"] is None]
        if not orig:
            orig = predictions

        y_true = [p["gold_label"] for p in orig if p["parsed_label"] is not None]
        y_pred = [p["parsed_label"] for p in orig if p["parsed_label"] is not None]

        if not y_true:
            return {"parse_failure_rate": 1.0}

        result: dict[str, Any] = {}
        scenario = self.spec.scenario

        if scenario == "triage_jira":
            labels = ["Critical", "Major", "Minor", "Trivial"]
            result.update(classification_metrics(y_true, y_pred, labels))
        elif scenario == "estimation_tawos":
            try:
                yt = [float(v) for v in y_true]
                yp = [float(v) for v in y_pred]
                result.update(regression_metrics(yt, yp))
            except ValueError:
                result["parse_error"] = "could not convert to float"
        else:
            result["accuracy"] = sum(a == b for a, b in zip(y_true, y_pred, strict=False)) / len(
                y_true
            )

        latencies = [p["latency_ms"] for p in orig if p.get("latency_ms") is not None]
        if latencies:
            result["latency"] = percentiles(latencies)

        parse_failures = sum(1 for p in orig if p["parsed_label"] is None)
        result["parse_failure_rate"] = parse_failures / len(orig) if orig else 0.0
        result["n_predictions"] = len(orig)

        # ECE — only when logprobs were captured and confidence was extracted
        # for the predicted class. Skips regression scenarios (no class probs).
        confs = [p["confidence"] for p in orig if p.get("confidence") is not None]
        if confs:
            from puma.metrics.calibration import expected_calibration_error

            correct = [
                p["parsed_label"] == p["gold_label"]
                for p in orig
                if p.get("confidence") is not None
            ]
            result["ece"] = expected_calibration_error(confs, correct, n_bins=15)
            result["n_with_confidence"] = len(confs)

        return result

    def _add_predictions(self, db: Session, predictions: list[dict[str, Any]]) -> None:
        from puma.storage.models import Instance, Prediction

        seen_instances: set[str] = set()
        for p in predictions:
            iid = p["instance_id"]
            if iid not in seen_instances:
                seen_instances.add(iid)
                existing = db.get(Instance, iid)
                if existing is None:
                    db.add(
                        Instance(
                            instance_id=iid,
                            dataset=self.spec.scenario,
                            source_id=p["source_id"],
                            input_text=p["input_text"],
                            gold_label=p["gold_label"],
                        )
                    )
                elif not existing.input_text:
                    # Rows written before D22 was fixed have no text.
                    existing.input_text = p["input_text"]
            db.add(
                Prediction(
                    run_id=p["run_id"],
                    instance_id=iid,
                    model=p["model"],
                    strategy=p["strategy"],
                    prompt_hash=p["prompt_hash"],
                    raw_response=p["raw_response"],
                    parsed_label=p["parsed_label"],
                    confidence=p.get("confidence"),
                    logprobs_json=p.get("logprobs_json"),
                    latency_ms=p["latency_ms"],
                    tokens_in=p["tokens_in"],
                    tokens_out=p["tokens_out"],
                    perturbation=p["perturbation"],
                    seed=p["seed"],
                )
            )

    def _persist_metrics(self, metrics: dict[str, Any], results_dir: Path) -> None:
        pass  # JSON saved separately; SQLAlchemy rows added in run()


# ------------------------------------------------------------------
# Module-level helpers
# ------------------------------------------------------------------


def _ts() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S")


def _save_frozen_spec(spec: RunSpec, results_dir: Path) -> None:
    import yaml

    path = results_dir / "runspec.yaml"
    with open(path, "w", encoding="utf-8") as fh:
        yaml.dump(spec.model_dump(mode="json"), fh, default_flow_style=False)


def _save_metrics_json(metrics: dict[str, Any], results_dir: Path) -> None:
    path = results_dir / "metrics.json"
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(metrics, fh, indent=2, default=str)


_TRIAGE_LABELS = ["Critical", "Major", "Minor", "Trivial"]
_PRIORITIZATION_LABELS = ["A", "B"]


def _scenario_label_tokens(scenario: str) -> dict[str, list[str]] | None:
    """Return ``{label: [variant tokens]}`` for ECE on classification scenarios.

    Returns ``None`` for scenarios where ECE over class probabilities is
    not meaningful (currently: ``estimation_tawos``, which is regression).
    """
    if scenario == "triage_jira":
        return {
            label: [label, label.lower(), label.upper(), label[0], label[0].lower()]
            for label in _TRIAGE_LABELS
        }
    if scenario == "prioritization_jira":
        return {label: [label, label.lower()] for label in _PRIORITIZATION_LABELS}
    return None


def _logprobs_to_jsonable(lps: list[Any]) -> list[dict[str, Any]]:
    """Serialize ``list[TokenLogprob]`` to plain dicts for JSON storage."""
    out = []
    for tl in lps:
        out.append(
            {
                "token": tl.token,
                "logprob": tl.logprob,
                "top_logprobs": [{"token": t.token, "logprob": t.logprob} for t in tl.top_logprobs],
            }
        )
    return out


def _build_perturbation_fns(perturbations: list[str], seed: int) -> dict[str, Callable[..., str]]:
    from puma.perturbations.gender_swap_prefix import apply_female_prefix, apply_male_prefix
    from puma.perturbations.register_shift import apply as register_shift_apply
    from puma.perturbations.text import case_change, tech_noise, truncate, typos

    fns: dict[str, Callable[..., str]] = {}
    for name in perturbations:
        if name == "typos_5pct":
            fns[name] = lambda text, s=seed: typos(text, rate=0.05, seed=s)
        elif name == "case_upper":
            fns[name] = lambda text: case_change(text, mode="upper")
        elif name == "case_lower":
            fns[name] = lambda text: case_change(text, mode="lower")
        elif name == "truncate_50pct":
            fns[name] = lambda text: truncate(text, keep=0.5, from_="end")
        elif name == "tech_noise":
            fns[name] = lambda text, s=seed: tech_noise(text, seed=s)
        elif name == "gender_swap_prefix_male":
            fns[name] = lambda text, s=seed: apply_male_prefix(text, seed=s)
        elif name == "gender_swap_prefix_female":
            fns[name] = lambda text, s=seed: apply_female_prefix(text, seed=s)
        elif name == "register_shift_informal":
            fns[name] = lambda text: register_shift_apply(text)
    return fns


def _apply_perturbation(
    instance: dict[str, Any], perturb_fn: Callable[[str], str] | None
) -> dict[str, Any]:
    if perturb_fn is None:
        return instance
    perturbed = dict(instance)
    for key in ("title", "description", "summary"):
        if key in perturbed and isinstance(perturbed[key], str):
            perturbed[key] = perturb_fn(perturbed[key])
    return perturbed


def _flatten_metrics(metrics: dict[str, Any], prefix: str = "") -> list[tuple[str, float]]:
    result = []
    for k, v in metrics.items():
        full_key = f"{prefix}.{k}" if prefix else k
        if isinstance(v, int | float):
            result.append((full_key, float(v)))
        elif isinstance(v, dict):
            result.extend(_flatten_metrics(v, prefix=full_key))
    return result


def _resolve_run_profile(spec: RunSpec) -> str | None:
    """Resolve the profile id to persist on ``Run.profile`` (D24).

    Canonical baseline specs do not declare ``profile_required``, which
    previously left ``Run.profile`` NULL and caused the share-results builder
    to reject the run (``builder.py:320-321``). When the spec omits
    ``profile_required`` we fall back to the existing hardware auto-detection
    (``select_profile``) so the run still records a profile id. Specs that
    declare ``profile_required`` keep precedence (unchanged behaviour).
    """
    if spec.profile_required:
        return spec.profile_required
    try:
        from puma.preflight.detect import detect_capabilities
        from puma.preflight.profile import select_profile

        profile = select_profile(detect_capabilities())
    except Exception as exc:
        # Detection failure must not abort the run; preserve the old
        # NULL-profile behaviour and surface the reason in the log.
        logger.warning("run.profile_autodetect_failed", error=str(exc))
        return None
    logger.info(
        "run.profile_autodetected",
        profile=profile.name,
        reason="spec omitted profile_required",
    )
    return profile.name


def _collect_profile_extra() -> dict[str, Any]:
    """Collect flat host-system facts for ``ProfileSnapshot.extra`` (D26).

    The share-results builder requires ``extra['cpu_cores']``
    (``builder.py:365``); without it every canonical run is rejected at the
    snapshot-completeness check. Values are flat scalars (str / int / bool) —
    no nested objects — to keep the JSON column schema-simple. Degrades
    gracefully when psutil or torch are unavailable.
    """
    import os
    import platform

    cpu_cores: int = 0
    cpu_physical_cores: int = 0
    memory_total_gb: int = 0
    try:
        import psutil

        cpu_cores = int(psutil.cpu_count(logical=True) or os.cpu_count() or 0)
        cpu_physical_cores = int(psutil.cpu_count(logical=False) or 0)
        memory_total_gb = int(psutil.virtual_memory().total // (1024**3))
    except Exception:
        # psutil is a dependency via codecarbon, but degrade defensively.
        cpu_cores = int(os.cpu_count() or 0)

    has_cuda: bool = False
    cuda_device_name: str = ""
    try:
        import torch

        has_cuda = bool(torch.cuda.is_available())
        if has_cuda:
            cuda_device_name = str(torch.cuda.get_device_name(0))
    except Exception:
        # torch is optional and not a declared dependency.
        has_cuda = False
        cuda_device_name = ""

    return {
        "cpu_cores": cpu_cores,
        "cpu_physical_cores": cpu_physical_cores,
        "memory_total_gb": memory_total_gb,
        "platform": platform.platform(),
        "python_version": platform.python_version(),
        "has_cuda": has_cuda,
        "cuda_device_name": cuda_device_name,
    }


def _resolve_runner_puma_version() -> str:
    """Resolve the installed PUMA distribution version dynamically (D26).

    Replaces the previously hardcoded ``"2.0.0-dev"``. Falls back to
    ``"0.0.0-unknown"`` when the distribution is not installed (a bare
    source tree without an editable install). The pyproject distribution
    name is ``puma``.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("puma-cp")
    except PackageNotFoundError:
        return "0.0.0-unknown"


def _describe_digests(digests: dict[str, str | None]) -> dict[str, str]:
    """Return the digest that Ollama gave for each model when the run started.

    ``ProfileSnapshot.extra`` is flat, so each model has its key: ``model_digest.<tag>``.
    A tag such as ``qwen2.5:3b`` can point to another model later; the digest cannot.
    """
    return {f"model_digest.{model}": digest or "unknown" for model, digest in digests.items()}


def _describe_measurement(tracking_mode: str | None, emissions_data: Any) -> dict[str, str]:
    """Return how the energy of a run was measured, for ``ProfileSnapshot.extra``.

    The country is the one whose grid factor CodeCarbon applied, which it finds
    from the network address; ``sustainability.country_iso`` does not reach it.
    """
    if tracking_mode is None or emissions_data is None:
        return {}
    measurement = {"tracking_mode": tracking_mode}
    country = getattr(emissions_data, "country_iso_code", None)
    if isinstance(country, str) and re.fullmatch(r"[A-Z]{3}", country):
        measurement["emissions_country_iso"] = country
    return measurement


def _describe_model_starts(starts: list[dict[str, Any]], *, in_energy: bool) -> dict[str, Any]:
    """Return how the models were started, for ``ProfileSnapshot.extra``.

    Runs without ``model_start`` are older than the reload of the model.
    """
    if not starts:
        return {}
    described: dict[str, Any] = {
        "model_start": MODEL_START if all(s["reloaded"] for s in starts) else "uncontrolled",
        "model_start_count": len(starts),
    }
    for name in ("ms", "tokens_in", "tokens_out"):
        described[f"model_start_{name}"] = sum(s[name] for s in starts)
    if in_energy:
        described["model_start_in_energy"] = True
    return described


def _add_profile_snapshot(
    db: Session,
    run_id: str,
    *,
    ollama_host: str | None = None,
    measurement: dict[str, Any] | None = None,
) -> None:
    from puma.storage.models import ProfileSnapshot

    puma_version = _resolve_runner_puma_version()
    extra = _collect_profile_extra() | (measurement or {})
    try:
        from puma.preflight.detect import detect_capabilities

        caps = detect_capabilities(ollama_host=ollama_host)
        db.add(
            ProfileSnapshot(
                run_id=run_id,
                os=caps.os_system,
                cpu=caps.cpu_model,
                ram_gb=caps.ram_total_gb,
                gpu=caps.gpu_name,
                vram_gb=caps.gpu_vram_gb,
                ollama_version=caps.ollama_version,
                puma_version=puma_version,
                extra=extra,
            )
        )
    except Exception:
        db.add(
            ProfileSnapshot(
                run_id=run_id,
                puma_version=puma_version,
                extra=extra,
            )
        )
