"""Independent recovery verification from real telemetry. Never uses anything the agent said.

1. Settle: wait (up to settle_timeout) for the first fully healthy sample. The metrics window must
   first clear of pre-action samples, so this takes at least one window.
2. Observe: every sample must stay healthy for the whole observation window.

A sample is healthy only if all of these hold: error rate and p95 within the SLO, the scrape target
up, the service ready (api: /ready), and no alert rule firing for the service. Missing data or a failed
Prometheus query is never healthy.
"""

import time
from collections.abc import Callable

import httpx

from alerting.evaluator import evaluate, load_rules
from execution.policy import VerificationPolicy
from execution.schemas import RecoveryOutcome, VerificationResult, VerificationSample, new_id, now
from incidents import config
from incidents.telemetry import Prometheus

Sampler = Callable[[float], VerificationSample]
O = RecoveryOutcome


def classify(error_rate, p95, target_up, ready, firing, v: VerificationPolicy) -> str:
    if error_rate is None or p95 is None or target_up is None:
        return "missing"
    if (not target_up or ready is False or firing
            or error_rate > v.max_error_rate or p95 > v.max_p95_latency_s):
        return "degraded"
    return "healthy"


def telemetry_sampler(service: str, v: VerificationPolicy, prom: Prometheus | None = None) -> Sampler:
    prom = prom or Prometheus()
    rules = [r for r in load_rules()[0] if r.service == service]

    def sample(t_s: float) -> VerificationSample:
        try:
            snap = prom.snapshot(v.metrics_window)
            target_up = prom.targets_up().get(service)
            firing = [a.name for a in evaluate(prom, rules)]
        except (httpx.HTTPError, RuntimeError, ValueError) as exc:
            return VerificationSample(t_s=t_s, kind="error", detail=f"prometheus: {type(exc).__name__}")
        ready = None
        if service == "api":
            try:
                ready = httpx.get(f"{config.API_URL}/ready", timeout=3).status_code == 200
            except httpx.HTTPError:
                ready = False
        kind = classify(snap.error_rate, snap.p95_latency_s, target_up, ready, firing, v)
        return VerificationSample(t_s=t_s, kind=kind, error_rate=snap.error_rate, p95_latency_s=snap.p95_latency_s,
                                  target_up=target_up, ready=ready, firing_alerts=firing)

    return sample


def verify_recovery(
    service: str,
    incident_id: str,
    execution_id: str | None,
    v: VerificationPolicy,
    sampler: Sampler,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> VerificationResult:
    started_at, t0 = now(), clock()
    observation = v.observation_window_seconds if v.require_stable_observation else 0
    settle_deadline = t0 + v.settle_timeout_seconds
    hard_deadline = settle_deadline + observation + max(30.0, 2 * v.sample_interval_seconds)
    samples: list[VerificationSample] = []
    first_healthy: float | None = None

    def done(outcome: O, explanation: str) -> VerificationResult:
        return VerificationResult(
            verification_id=new_id("VERIFY"), incident_id=incident_id, execution_id=execution_id, service=service,
            outcome=outcome, explanation=explanation, thresholds=v.model_dump(), started_at=started_at,
            finished_at=now(), first_healthy_t_s=first_healthy, samples=samples,
        )

    while True:
        if clock() > hard_deadline:
            return done(O.VERIFICATION_TIMEOUT, "verification did not complete within its time budget")
        s = sampler(round(clock() - t0, 2))
        samples.append(s)
        if first_healthy is None:
            if s.kind == "healthy":
                first_healthy = s.t_s
                if observation == 0:
                    return done(O.RECOVERED, "healthy (stable observation not required)")
            elif clock() >= settle_deadline:
                if s.kind == "degraded":
                    return done(O.NOT_RECOVERED, f"still degraded after {v.settle_timeout_seconds}s: {_describe(s)}")
                return done(O.INSUFFICIENT_TELEMETRY,
                            f"could not establish health: {s.kind} telemetry ({s.detail or 'no data'})")
        else:
            if s.kind == "degraded":
                return done(O.UNSTABLE, f"healthy at {first_healthy}s, degraded again at {s.t_s}s: {_describe(s)}")
            if s.kind in ("missing", "error"):
                return done(O.INSUFFICIENT_TELEMETRY,
                            f"telemetry {s.kind} at {s.t_s}s during observation; stability cannot be confirmed")
            if s.t_s - first_healthy >= observation:
                return done(O.RECOVERED, f"healthy from {first_healthy}s for the full {observation}s observation window")
        sleep(v.sample_interval_seconds)


def _describe(s: VerificationSample) -> str:
    return (f"error_rate={s.error_rate}, p95={s.p95_latency_s}, target_up={s.target_up}, ready={s.ready}, "
            f"alerts={s.firing_alerts}")
