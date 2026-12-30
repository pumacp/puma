"""Shared helpers for dashboard view modules."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import streamlit as st

from puma.dashboard.data import mixed_runs

DB_PATH = Path("data/puma.db")


def no_data() -> None:
    """Render a placeholder message when the database has no runs."""
    st.info("No run data found. Run `puma run <spec.yaml>` first to generate results.")


def selected_runs() -> list[str]:
    """Sidebar-selected run IDs, or empty if the sidebar has not initialised yet."""
    runs: list[str] = st.session_state.get("selected_runs", [])
    return runs


def selected_models() -> list[str]:
    """Sidebar-selected model names, or empty if the sidebar has not initialised yet."""
    models: list[str] = st.session_state.get("selected_models", [])
    return models


def warn_mixed_runs(run_ids: pd.Series, db_path: Path) -> None:
    """Say which of these runs have one metric for several models or strategies."""
    mixed = sorted(set(run_ids) & mixed_runs(db_path))
    if mixed:
        st.warning(
            "These runs mix several models or strategies and have one metric for all of them, "
            "so it does not describe any single model: " + ", ".join(f"`{r}`" for r in mixed)
        )


def keep_runs_apart(preds: pd.DataFrame, perturbations: list[str] | None = None) -> pd.DataFrame:
    """Return the predictions of the perturbed runs, each one under its own name.

    The views pair every perturbed prediction with the original one of the same
    ``model``. When a model has several runs or strategies, their ``model`` becomes
    ``model (strategy, run_id)``, so that no prediction is paired with another run.
    """
    keys = ["model", "strategy", "run_id"]
    preds = preds.fillna({"strategy": ""})
    perturbed = preds["perturbation"].notna()
    if perturbations is not None:
        perturbed = preds["perturbation"].isin(perturbations)
    groups = preds.loc[perturbed, keys].drop_duplicates()
    several = groups["model"].value_counts().loc[lambda n: n > 1].index
    preds = preds.merge(groups, on=keys)
    names = preds["model"] + " (" + preds["strategy"] + ", " + preds["run_id"] + ")"
    return preds.assign(model=names.where(preds["model"].isin(several), preds["model"]))
