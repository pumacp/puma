"""Settings of a run-spec that validate but do not do what their name says."""

from __future__ import annotations

from puma.orchestrator.runspec import RunSpec


def spec_warnings(spec: RunSpec) -> list[str]:
    """Return one message per setting whose results would be misleading.

    The run is not blocked and the spec is not changed, so ``spec_hash`` is the same.
    """
    warnings = []
    for name in dict.fromkeys(spec.adaptation.strategy):
        if name in ("one-shot", "cot-few-shot") or name.startswith("few-shot-"):
            warnings.append(f"strategy {name}: no examples are sent to the model.")
        elif name == "self-consistency":
            warnings.append(f"strategy {name}: one call per instance, without majority voting.")
        elif name == "egi":
            warnings.append(f"strategy {name}: the clarifying turn is not sent.")
    if spec.scenario == "prioritization_jira":
        warnings.append(
            "scenario prioritization_jira: the correct answer is always A, "
            "so its accuracy does not measure prioritization."
        )
    models, strategies = len(set(spec.models)), len(set(spec.adaptation.strategy))
    if models * strategies > 1:
        warnings.append(
            f"the run mixes {models} model(s) and {strategies} strategy(ies): its metrics are "
            "for all of them together. To compare them, use one run-spec for each."
        )
    if spec.repeat > 1:
        warnings.append(f"repeat: {spec.repeat} is ignored; the spec runs once.")
    if spec.inference.format is not None:
        warnings.append("inference.format is ignored; it is not sent to the model.")
    return warnings
