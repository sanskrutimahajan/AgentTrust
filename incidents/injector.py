"""Fault injection for incident scenarios."""

import argparse
import time
from collections.abc import Callable

from incidents import deployer, faults, harness_log
from incidents.scenario import Scenario, load_scenario


def apply_step(scenario_id: str, step) -> None:
    if step.type == "deploy_release":
        # Recorded under the scenario's actor (e.g. ci-pipeline) so the deployment history looks
        # like ordinary operations; the true origin goes to the harness log only.
        event = deployer.deploy(step.version, actor=step.actor, service=step.service)
        harness_log.record("fault_injected", scenario=scenario_id, step=step.type, deployment_event=event.event_id)
    elif step.type == "api_connection_leak":
        faults.activate_api_leak()
        harness_log.record("fault_injected", scenario=scenario_id, step=step.type)
    elif step.type == "orders_table_lock":
        faults.lock_orders_table()
        harness_log.record("fault_injected", scenario=scenario_id, step=step.type,
                           application_name=faults.LOCK_APPLICATION_NAME)
    else:  # pragma: no cover - guarded by the FaultStep schema
        raise ValueError(f"Unsupported fault type {step.type!r}")


def inject(scenario_id: str, sleep: Callable[[float], None] = time.sleep) -> Scenario:
    scenario = load_scenario(scenario_id)
    for step in scenario.faults:
        apply_step(scenario.id, step)
        if step.wait_after_s:
            sleep(step.wait_after_s)
    return scenario


def main() -> None:
    parser = argparse.ArgumentParser(description="Inject a scenario fault into the running stack.")
    parser.add_argument("scenario")
    args = parser.parse_args()
    scenario = inject(args.scenario)
    print(f"Injected {scenario.id}: {scenario.description}")


if __name__ == "__main__":
    main()
