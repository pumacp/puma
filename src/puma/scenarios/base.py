"""Abstract base class for PUMA evaluation scenarios."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, ClassVar, Literal

import pandas as pd


class Scenario(ABC):
    """Base class for all evaluation scenarios."""

    name: ClassVar[str]
    dataset: ClassVar[str]
    task_type: ClassVar[Literal["classification", "regression", "ranking"]]
    labels: ClassVar[list[str]]

    @abstractmethod
    def sample(self, n: int, seed: int = 42) -> pd.DataFrame:
        """Return a reproducible random subset of n instances."""

    @abstractmethod
    def parse_response(self, raw: str) -> str | float | None:
        """Extract structured prediction from raw LLM text. Returns None if unparseable."""

    @abstractmethod
    def gold_label(self, instance: dict[str, Any]) -> str | float:
        """Return the ground-truth label for an instance dict (row from DataFrame)."""

    @abstractmethod
    def instance_id(self, instance: dict[str, Any]) -> str:
        """Return the instance's identifier, the same one in every run.

        It is part of the predictions hash and pairs predictions across runs,
        models and perturbations, so it must depend on the dataset row only.
        """

    def source_id(self, instance: dict[str, Any]) -> str:
        """Return the identifier stored as ``instances.source_id``."""
        return self.instance_id(instance)

    def input_text(self, instance: dict[str, Any]) -> str:
        """Return the unperturbed text shown to the model, for inspection."""
        parts = (instance.get("title"), instance.get("description"))
        return "\n\n".join(p for p in parts if isinstance(p, str) and p)
