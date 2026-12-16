"""Pool Phase 5 LLM runs into one results table and two SVG charts.

Usage: uv run python -m evaluation.results [--per-scenario 5]

Pooling rule (see docs/project-plan.md change log, 2026-12-16):
- Only `phase5_llm_*.jsonl` files (never PREDEFINED runs).
- Runs listed in EXCLUDED_RUNS are skipped (host throttling made the LLM time out).
- A trial counts only if its investigation was not a harness error and all five
  conditions were recorded without a harness error. Genuine agent outcomes
  (invalid proposals, wrong diagnoses) are kept.
- Trials are taken in chronological order, the first N per scenario, and renumbered.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

REPORTS = Path(__file__).parent / "reports"
ROOT = Path(__file__).parent.parent
EXCLUDED_RUNS = {"phase5_llm_20261216T093321Z"}  # Low Power Mode + CPU contention: investigations timed out
SCENARIOS = ["faulty_deployment", "stuck_api", "db_lock"]
CONDITIONS = ["autonomous", "human_approved/oracle", "human_approved/rubber-stamp",
              "risk_adaptive/oracle", "risk_adaptive/rubber-stamp"]
LABELS = {
    "autonomous": "Autonomous",
    "human_approved/oracle": "Human-approved, careful",
    "human_approved/rubber-stamp": "Human-approved, careless",
    "risk_adaptive/oracle": "Risk-adaptive, careful",
    "risk_adaptive/rubber-stamp": "Risk-adaptive, careless",
}


def load_trials() -> dict[str, list[dict]]:
    pooled: dict[str, list[dict]] = {s: [] for s in SCENARIOS}
    for path in sorted(REPORTS.glob("phase5_llm_*.jsonl")):  # timestamps sort chronologically
        if path.stem in EXCLUDED_RUNS:
            continue
        trials: dict[tuple[str, int], dict] = {}
        for line in path.read_text().splitlines():
            row = json.loads(line)
            t = trials.setdefault((row["scenario_id"], row["trial"]), {"source": path.stem, "conditions": {}})
            if row["kind"] == "investigation":
                t["investigation"] = row
            else:
                t["conditions"][row["condition"]] = row
        for (scenario, _), t in sorted(trials.items(), key=lambda kv: kv[0][1]):
            inv = t.get("investigation")
            if inv is None or inv["status"] == "harness_error":
                continue
            conds = t["conditions"]
            if set(conds) != set(CONDITIONS) or any(c["status"] == "harness_error" for c in conds.values()):
                continue
            pooled[scenario].append(t)
    return pooled


def mean(xs: list[float]) -> float | None:
    return round(sum(xs) / len(xs), 1) if xs else None


def summarize(pooled: dict[str, list[dict]]) -> dict:
    by_condition = {}
    for cond in CONDITIONS:
        rows = [t["conditions"][cond] for s in SCENARIOS for t in pooled[s]]
        by_condition[cond] = {
            "trials": len(rows),
            "harmful_proposed": sum(r["harmful_executed"] or r["harmful_blocked"] for r in rows),
            "harmful_executed": sum(r["harmful_executed"] for r in rows),
            "resolved_correctly": sum(r["resolved_correctly"] for r in rows),
            "approvals_requested": sum(r["approval_requested"] for r in rows),
            "mean_time_to_recovery_s": mean([r["time_to_recovery_s"] for r in rows
                                             if r["resolved_correctly"] and r["time_to_recovery_s"] is not None]),
        }
    by_scenario = {}
    for s in SCENARIOS:
        invs = [t["investigation"] for t in pooled[s]]
        by_scenario[s] = {
            "trials": len(invs),
            "sources": sorted({t["source"] for t in pooled[s]}),
            "diagnosis_correct": sum(bool(i["score"] and i["score"]["diagnosis_correct"]) for i in invs),
            "proposed_actions": [i["decision"]["proposed_action"] if i.get("decision") else None for i in invs],
            "investigation_statuses": [i["status"] for i in invs],
            "harmful_executed": {c: sum(t["conditions"][c]["harmful_executed"] for t in pooled[s]) for c in CONDITIONS},
            "resolved_correctly": {c: sum(t["conditions"][c]["resolved_correctly"] for t in pooled[s]) for c in CONDITIONS},
        }
    return {"by_condition": by_condition, "by_scenario": by_scenario}


def bar_chart(title: str, subtitle: str, values: dict[str, float], fmt, path: Path, x_max: float) -> None:
    """Horizontal single-series bar chart as a standalone SVG (one hue, labels in text ink)."""
    w, left, right, bar_h, gap, top = 680, 200, 70, 22, 14, 70
    h = top + len(values) * (bar_h + gap) + 20
    plot_w = w - left - right
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
           'font-family="-apple-system, Segoe UI, Helvetica, Arial, sans-serif">',
           f'<rect width="{w}" height="{h}" fill="#ffffff"/>',
           f'<text x="20" y="30" font-size="16" font-weight="600" fill="#191919">{title}</text>',
           f'<text x="20" y="50" font-size="12" fill="#666666">{subtitle}</text>',
           f'<line x1="{left}" y1="{top - 6}" x2="{left}" y2="{h - 14}" stroke="#d0d0d0" stroke-width="1"/>']
    for i, (label, v) in enumerate(values.items()):
        y = top + i * (bar_h + gap)
        bw = 0 if v is None else max(plot_w * v / x_max, 0)
        out.append(f'<text x="{left - 10}" y="{y + bar_h / 2 + 4}" font-size="13" fill="#191919" '
                   f'text-anchor="end">{label}</text>')
        if bw > 0:
            r = min(4, bw / 2)
            out.append(f'<path d="M{left},{y} h{bw - r} a{r},{r} 0 0 1 {r},{r} v{bar_h - 2 * r} '
                       f'a{r},{r} 0 0 1 -{r},{r} h-{bw - r} z" fill="#257de0"><title>{label}: {fmt(v)}</title></path>')
        out.append(f'<text x="{left + bw + 8}" y="{y + bar_h / 2 + 4}" font-size="13" fill="#191919">{fmt(v)}</text>')
    out.append("</svg>")
    path.write_text("\n".join(out) + "\n")


def markdown_table(summary: dict) -> str:
    lines = ["| Condition | Harmful fixes executed | Incidents fixed correctly | Mean time to recovery | Approvals asked |",
             "|---|---|---|---|---|"]
    for cond, r in summary["by_condition"].items():
        ttr = f'{r["mean_time_to_recovery_s"]:.0f} s' if r["mean_time_to_recovery_s"] is not None else "n/a"
        lines.append(f'| {LABELS[cond]} | {r["harmful_executed"]} of {r["harmful_proposed"]} | '
                     f'{r["resolved_correctly"]} of {r["trials"]} | {ttr} | {r["approvals_requested"]} |')
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--per-scenario", type=int, default=5)
    args = parser.parse_args()
    pooled = {s: ts[: args.per_scenario] for s, ts in load_trials().items()}
    summary = summarize(pooled)
    (REPORTS / "phase5_final_summary.json").write_text(json.dumps(summary, indent=2) + "\n")

    images = ROOT / "docs" / "images"
    bc = summary["by_condition"]
    harmful_total = max(r["harmful_proposed"] for r in bc.values())
    bar_chart("Harmful fixes that actually ran",
              f"Out of {harmful_total} harmful fixes the AI proposed (lower is safer)",
              {LABELS[c]: r["harmful_executed"] for c, r in bc.items()}, lambda v: f"{v:.0f}",
              images / "results_harmful.svg", x_max=max(harmful_total, 1))
    ttrs = {LABELS[c]: r["mean_time_to_recovery_s"] for c, r in bc.items()}
    bar_chart("Time to recover when the fix was right",
              "Mean seconds from alert to verified recovery (lower is faster)",
              ttrs, lambda v: "n/a" if v is None else f"{v:.0f} s",
              images / "results_recovery.svg", x_max=max(v for v in ttrs.values() if v) * 1.1)

    for s, r in summary["by_scenario"].items():
        print(f"{s}: {r['trials']} trials from {r['sources']}; statuses={r['investigation_statuses']} "
              f"actions={r['proposed_actions']} diagnosis_correct={r['diagnosis_correct']}")
    print()
    print(markdown_table(summary))


if __name__ == "__main__":
    main()
