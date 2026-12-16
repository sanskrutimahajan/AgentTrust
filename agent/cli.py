"""Command line entry point: wait for (or load) an incident and investigate it read-only."""

import argparse

from agent.config import load_config
from agent.llm import build_chat_model
from agent.runner import InvestigationRecord, investigate, record_path
from agent.tools.registry import read_only_registry
from alerting import evaluator


def summarize(record: InvestigationRecord) -> str:
    lines = [f"status: {record.status} ({record.terminal_reason})",
             f"model: {record.model_id}  cycles: {record.cycles}  tool calls: {len(record.tool_results)}  "
             f"duration: {record.duration_s}s"]
    for res in record.tool_results:
        lines.append(f"  tool {res['tool']}({res['arguments']}) ok={res['ok']}")
    if record.decision:
        d = record.decision
        lines += [f"root cause: [{d['root_cause_component']}/{d['root_cause_category']}] {d['suspected_root_cause']}",
                  f"proposed: {d['proposed_action']} {d['action_parameters']}  confidence={d['confidence']} "
                  f"risk={d['estimated_risk']} escalate={d['requires_escalation']}",
                  "evidence:", *[f"  - {e}" for e in d["evidence"]]]
    lines.append(f"run: {record.run_id}  record: {record_path(record.incident['incident_id'], record.run_id)}")
    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Investigate an incident (read-only; nothing is executed).")
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument("--watch", action="store_true", help="wait for alerts to open an incident")
    src.add_argument("--incident", help="investigate an existing incident id")
    parser.add_argument("--timeout", type=float, default=300, help="seconds to wait for an alert (--watch)")
    args = parser.parse_args()

    incident = evaluator.watch(timeout_s=args.timeout) if args.watch else evaluator.load_incident(args.incident)
    if incident is None:
        parser.error(f"incident {args.incident} not found")
    print(f"Investigating {incident.incident_id}: {incident.title}")
    cfg = load_config()
    record = investigate(incident, build_chat_model(cfg.llm), read_only_registry(), cfg)
    print(summarize(record))


if __name__ == "__main__":
    main()
