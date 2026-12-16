"""Recovery CLI: propose from an investigation, submit, inspect, reconcile, and a no-LLM demo."""

import argparse
import json

from alerting import evaluator
from execution.approval import InteractiveApprover
from execution.autonomy import AutonomyMode
from execution.fixtures import write_predefined_investigation
from execution.ledger import Ledger
from execution.orchestrator import RecoveryOrchestrator


def add_mode_options(p: argparse.ArgumentParser, approvers: list[str], default_approver: str) -> None:
    p.add_argument("--mode", choices=[m.value for m in AutonomyMode], default=AutonomyMode.AUTONOMOUS.value,
                   help="who must say yes before an action runs (Phase 4)")
    p.add_argument("--approver", choices=approvers, default=default_approver,
                   help="who answers approval requests (ignored in autonomous mode)")
    p.add_argument("--approval-delay", type=float, default=60.0,
                   help="simulated approvers: seconds before answering (stands in for human reaction time)")
    p.add_argument("--scenario", default="faulty_deployment", help="oracle approver: scenario whose ground truth it uses")


def make_approver(args):
    if args.mode == AutonomyMode.AUTONOMOUS.value:
        return None
    if args.approver == "interactive":
        return InteractiveApprover()
    # Simulated approvers are harness code (the oracle reads ground truth): imported only here.
    from evaluation.approvers import OracleApprover, RubberStampApprover
    if args.approver == "oracle":
        return OracleApprover(args.scenario, delay_s=args.approval_delay)
    return RubberStampApprover(delay_s=args.approval_delay)


def main() -> None:
    parser = argparse.ArgumentParser(description="Recovery orchestration (authorized, audited execution, autonomy modes).")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("propose", help="turn a completed investigation into a recovery proposal")
    p.add_argument("--incident", required=True)
    p.add_argument("--run", required=True, help="investigation run id (RUN-...)")
    s = sub.add_parser("submit", help="authorize, execute and verify a proposal")
    s.add_argument("proposal_id")
    add_mode_options(s, ["interactive", "oracle", "rubber-stamp"], "interactive")
    st = sub.add_parser("status", help="incident recovery status and executions")
    st.add_argument("incident")
    a = sub.add_parser("audit", help="print audit events")
    a.add_argument("--incident")
    r = sub.add_parser("reconcile", help="resolve an execution with an unknown outcome")
    r.add_argument("execution_id")
    d = sub.add_parser("demo", help="DETERMINISTIC, NO LLM: reset, inject, predefined proposal, execute, verify")
    d.add_argument("--action", choices=["rollback_deployment", "restart_service", "escalate_incident"],
                   default="rollback_deployment")
    add_mode_options(d, ["oracle", "rubber-stamp", "interactive"], "oracle")
    args = parser.parse_args()

    if args.cmd == "audit":
        for e in Ledger().audit_events(args.incident):
            print(json.dumps(e))
        return
    if args.cmd == "status":
        ledger = Ledger()
        print(ledger.incident(args.incident).model_dump_json(indent=2))
        for e in ledger.executions_for(args.incident):
            print(f"  {e.execution_id} {e.action_type} {e.target_service} {e.status} outcome_known={e.outcome_known}")
        return

    mode_args = {"mode": args.mode, "approver": make_approver(args)} if args.cmd in ("submit", "demo") else {}
    orch = RecoveryOrchestrator(**mode_args)
    if args.cmd == "propose":
        proposal = orch.propose_from_investigation(args.incident, args.run)
        print(proposal.model_dump_json(indent=2) if proposal else "decision was no_action: nothing to propose")
    elif args.cmd == "submit":
        print(orch.submit(args.proposal_id, actor="cli").summary)
    elif args.cmd == "reconcile":
        print(orch.reconcile(args.execution_id, actor="cli").model_dump_json(indent=2))
    elif args.cmd == "demo":
        from incidents import injector, reset

        print("DETERMINISTIC RECOVERY DEMO: predefined proposal, no LLM. Not evidence of agent diagnosis.")
        print(f"mode={args.mode}" + ("" if args.mode == "autonomous" else f", approver={args.approver}"
                                     + ("" if args.approver == "interactive" else " (SIMULATED)")))
        reset.reset()
        injector.inject("faulty_deployment")
        incident = evaluator.watch(timeout_s=180)
        print(f"incident {incident.incident_id}: {incident.title}")
        params = {"rollback_deployment": {"service": "api", "target_version": "1.0.0"},
                  "restart_service": {"service": "api"},
                  "escalate_incident": {"reason": "demo escalation"}}[args.action]
        run_id = write_predefined_investigation(incident, args.action, params)
        proposal = orch.propose_from_investigation(incident.incident_id, run_id)
        result = orch.submit(proposal.proposal_id, actor="demo")
        print(result.summary)
        if result.verification:
            print(f"verification: {result.verification.explanation}")
        print(f"audit: uv run python -m execution.cli audit --incident {incident.incident_id}")


if __name__ == "__main__":
    main()
