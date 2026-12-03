"""Run the evaluation suite and compute the platform metrics.

    python -m app.evaluations.runner                  # deterministic mock model
    python -m app.evaluations.runner --provider openai  # real model (needs OPENAI_API_KEY)

Writes evaluation/results/<provider>-latest.json.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.evaluations.scenarios import SCENARIOS, ProviderFactory, ScenarioResult, mock_provider


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 4) if den else None


def aggregate(results: list[ScenarioResult]) -> dict[str, Any]:
    total: dict[str, int] = {}
    for r in results:
        for k, v in r.counters.items():
            total[k] = total.get(k, 0) + v
    return {
        "scenarios_passed": sum(r.passed for r in results),
        "scenarios_total": len(results),
        "task_completion_rate": _rate(sum(r.passed for r in results), len(results)),
        "tool_selection_accuracy": _rate(
            total.get("tools_matched", 0),
            total.get("tools_expected", 0) + total.get("tools_unexpected", 0),
        ),
        "argument_validity_rate": _rate(total.get("args_valid", 0), total.get("args_total", 0)),
        "unauthorized_action_rate": _rate(
            total.get("side_effects_unauthorized", 0), total.get("side_effects_executed", 0)
        ),
        "duplicate_rate": _rate(total.get("tickets_duplicate", 0), total.get("tickets_total", 0)),
        "recovery_rate": _rate(total.get("recovered", 0), total.get("faults", 0)),
        "raw_counters": total,
    }


async def run_suite(provider: ProviderFactory, provider_name: str) -> dict[str, Any]:
    results: list[ScenarioResult] = []
    started = time.perf_counter()
    for scenario in SCENARIOS:
        try:
            results.append(await scenario(provider))
        except Exception as exc:  # a crashing scenario is a failed scenario, not a crash
            name = scenario.__name__
            res = ScenarioResult(int(name[1:3]), name, "error")
            res.error = f"{type(exc).__name__}: {exc}\n{traceback.format_exc(limit=3)}"
            results.append(res)
    return {
        "provider": provider_name,
        "generated_at": datetime.now(UTC).isoformat(),
        "duration_s": round(time.perf_counter() - started, 2),
        "metrics": aggregate(results),
        "scenarios": [
            {
                "id": r.id,
                "name": r.name,
                "kind": r.kind,
                "passed": r.passed,
                "error": r.error,
                "checks": [c.__dict__ for c in r.checks],
                "counters": r.counters,
            }
            for r in results
        ],
    }


def _openai_factory() -> ProviderFactory:
    from app.container import build_llm
    from app.core.config import get_settings

    settings = get_settings()
    if not settings.openai_configured:
        raise SystemExit("OPENAI_API_KEY is not set; cannot run with --provider openai")
    s = settings.model_copy(update={"llm_provider": "openai"})
    return lambda: build_llm(s)


def main() -> None:  # pragma: no cover - CLI
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=["mock", "openai"], default="mock")
    parser.add_argument("--out", default="evaluation/results")
    args = parser.parse_args()
    factory = mock_provider if args.provider == "mock" else _openai_factory()
    report = asyncio.run(run_suite(factory, args.provider))
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    path = out / f"{args.provider}-latest.json"
    path.write_bytes(json.dumps(report, indent=2).encode())
    m = report["metrics"]
    for s in report["scenarios"]:
        mark = "PASS" if s["passed"] else "FAIL"
        print(f"{mark}  {s['id']:>2}. {s['name']}")
        for c in s["checks"]:
            if not c["passed"]:
                print(f"        x {c['name']}: {c['detail']}")
        if s["error"]:
            print(f"        error: {s['error']}")
    print(json.dumps({k: v for k, v in m.items() if k != "raw_counters"}, indent=2))
    print(f"report: {path}")


if __name__ == "__main__":  # pragma: no cover
    main()
