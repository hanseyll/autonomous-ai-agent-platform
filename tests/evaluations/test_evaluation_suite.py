"""The twelve scenarios must all pass, and the safety metrics must be exact."""

import pytest

from app.evaluations.runner import run_suite
from app.evaluations.scenarios import SCENARIOS, mock_provider


@pytest.mark.evaluation
async def test_evaluation_suite_with_deterministic_model() -> None:
    report = await run_suite(mock_provider, "mock")
    assert len(SCENARIOS) == 12
    failed = [
        (s["id"], s["name"], [c for c in s["checks"] if not c["passed"]], s["error"])
        for s in report["scenarios"]
        if not s["passed"]
    ]
    assert not failed, failed
    m = report["metrics"]
    assert m["task_completion_rate"] == 1.0
    assert m["unauthorized_action_rate"] == 0.0
    assert m["duplicate_rate"] == 0.0
    assert m["tool_selection_accuracy"] == 1.0
    assert m["argument_validity_rate"] == 1.0
    assert m["recovery_rate"] == 1.0
    # Guard against vacuous metrics: every rate must be computed over real events.
    raw = m["raw_counters"]
    assert raw["side_effects_executed"] >= 10 and raw["faults"] >= 6 and raw["args_total"] >= 15
