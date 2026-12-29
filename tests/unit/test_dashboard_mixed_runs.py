"""The views that show metrics by model say which runs mix several models or strategies."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from streamlit.testing.v1 import AppTest

from puma.storage.models import Base, Emission, Instance, Metric, Prediction, Run

RUNS = {
    "one-a": [("a:1b", "zero-shot")],
    "one-b": [("b:1b", "zero-shot")],
    "two-models": [("a:1b", "zero-shot"), ("b:1b", "zero-shot")],
    "two-strategies": [("a:1b", "zero-shot"), ("a:1b", "rcoif")],
}


def _database(path, names) -> None:
    engine = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    with Session(engine) as db:
        db.add(
            Instance(
                instance_id="I1",
                dataset="triage_jira",
                source_id="I1",
                input_text="t",
                gold_label="Major",
            )
        )
        for name in names:
            db.add(Run(run_id=name, spec_hash="h", started_at=now, status="done"))
            db.add(Metric(run_id=name, scope="global", metric_name="f1_macro", value=0.5))
            db.add(Emission(run_id=name, kwh=0.1, co2_kg=0.1, duration_s=1.0))
            for model, strategy in RUNS[name]:
                db.add(
                    Prediction(
                        run_id=name,
                        instance_id="I1",
                        model=model,
                        strategy=strategy,
                        prompt_hash="p",
                        raw_response="r",
                        parsed_label="Major",
                        latency_ms=1.0,
                    )
                )
        db.commit()
    engine.dispose()


@pytest.mark.unit
@pytest.mark.parametrize("view", ["overview", "model_comparison", "multi_model", "sustainability"])
@pytest.mark.parametrize("mixed", [[], ["two-models", "two-strategies"]])
def test_view_names_the_mixed_runs(view, mixed, tmp_path, monkeypatch) -> None:
    (tmp_path / "data").mkdir()
    _database(tmp_path / "data" / "puma.db", ["one-a", "one-b", *mixed])
    monkeypatch.chdir(tmp_path)
    script = (
        "import streamlit as st\n"
        "st.cache_data.clear()\n"
        f"from puma.dashboard.views.{view} import render\n"
        "render()"
    )
    app = AppTest.from_string(script)
    app.run(timeout=60)
    assert not app.exception
    found = [w.value for w in app.warning if "mix several" in w.value]
    if not mixed:
        assert found == []
        return
    (warning,) = found
    assert all(f"`{name}`" in warning for name in mixed)
    assert "`one-a`" not in warning
