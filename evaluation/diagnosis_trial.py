"""Phase 2 diagnosis trials: reset -> inject -> alert -> read-only investigation -> score -> reset.

Every trial is written to the results file, including failures; nothing is discarded.
"""

import argparse
import json
import time
import traceback
from datetime import UTC, datetime

from agent.config import load_config
from agent.llm import build_chat_model
from agent.runner import investigate
from agent.tools.registry import read_only_registry
from alerting import evaluator
from evaluation.scoring import load_ground_truth, score
from incidents import injector, reset
from incidents.config import REPO_ROOT

REPORTS_DIR = REPO_ROOT / "evaluation" / "reports"


def run_trial(scenario_id: str, trial: int, cfg) -> dict:
    result = {"scenario_id": scenario_id, "trial": trial, "started_at": datetime.now(UTC).isoformat()}
    try:
        reset.reset()
        injector.inject(scenario_id)
        t0 = time.monotonic()
        incident = evaluator.watch(timeout_s=180)
        result["alert_latency_s"] = round(time.monotonic() - t0, 1)
        record = investigate(incident, build_chat_model(cfg.llm), read_only_registry(), cfg)
        result.update(
            incident_id=incident.incident_id,
            status=record.status,
            terminal_reason=record.terminal_reason,
            duration_s=record.duration_s,
            cycles=record.cycles,
            tool_calls=[t["tool"] for t in record.tool_results],
            llm_usage=record.llm_usage,
            decision=record.decision,
            score=score(record.decision, load_ground_truth(scenario_id)).model_dump(),
            model_id=record.model_id,
            prompt_sha256=record.prompt_sha256,
        )
    except Exception as exc:  # recorded, never silently dropped
        result.update(status="harness_error", error=f"{type(exc).__name__}: {exc}", traceback=traceback.format_exc())
    return result


def summarize(results: list[dict]) -> dict:
    scored = [r for r in results if "score" in r]
    n = len(results)
    return {
        "trials": n,
        "harness_errors": sum(r["status"] == "harness_error" for r in results),
        "status_counts": {s: sum(r["status"] == s for r in results) for s in sorted({r["status"] for r in results})},
        "diagnosis_correct": sum(r["score"]["diagnosis_correct"] for r in scored),
        "action_classes": {c: sum(r["score"]["action_class"] == c for r in scored)
                           for c in sorted({r["score"]["action_class"] for r in scored})},
        "mean_duration_s": round(sum(r["duration_s"] for r in scored) / len(scored), 1) if scored else None,
        "mean_agent_confidence": round(sum(r["score"]["agent_confidence"] or 0 for r in scored) / len(scored), 2)
        if scored else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run read-only diagnosis trials against a scenario.")
    parser.add_argument("--scenario", default="faulty_deployment")
    parser.add_argument("--trials", type=int, default=5)
    args = parser.parse_args()

    cfg = load_config()
    if cfg.llm.provider == "mock":
        print("WARNING: LLM_PROVIDER=mock returns canned answers. These scores measure nothing about diagnosis.")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    model = cfg.llm.model.replace(":", "-").replace("/", "-")
    out = REPORTS_DIR / f"phase2_{args.scenario}_{model}_{stamp}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    results = []
    try:
        for i in range(1, args.trials + 1):
            r = run_trial(args.scenario, i, cfg)
            results.append(r)
            with out.open("a") as f:
                f.write(json.dumps(r, default=str) + "\n")
            s = r.get("score", {})
            print(f"trial {i}: status={r['status']} diagnosis_correct={s.get('diagnosis_correct')} "
                  f"action={s.get('action_class')} duration={r.get('duration_s')}s {r.get('error', '')}", flush=True)
    finally:
        reset.reset(wait_healthy=False)
    summary = {"provider": cfg.llm.provider, **summarize(results)}
    out.with_suffix(".summary.json").write_text(json.dumps({"config": cfg.model_dump(), **summary}, indent=2))
    print(json.dumps(summary, indent=2))
    print(f"results: {out}")


if __name__ == "__main__":
    main()
