import json
import subprocess

import pytest

from incidents import containers, reset

API_ID = "a" * 64
ORD_ID = "b" * 64


def fake_runner(tag_ids: dict[str, str | None], running_image: dict[str, str], state="running", restarts=0):
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        if argv[:2] == ["docker", "compose"] and "ps" in argv:
            # Like real Docker: once a tag is rebuilt, `ps` shows the container's bare image ID, not the tag.
            api_ps_image = running_image["api"] if tag_ids.get("agenttrust/api:1.0.0") != running_image["api"] \
                else "agenttrust/api:1.0.0"
            rows = [{"ID": API_ID[:12], "Service": "api", "Image": api_ps_image, "State": state, "Health": "healthy"},
                    {"ID": ORD_ID[:12], "Service": "orders", "Image": "agenttrust/orders:1.0.0", "State": "running", "Health": ""},
                    {"ID": "not-hex; rm", "Service": "evil", "Image": "x", "State": "running"}]
            return subprocess.CompletedProcess(argv, 0, stdout="\n".join(json.dumps(r) for r in rows))
        if argv[:2] == ["docker", "inspect"]:
            lines = [f"{API_ID}|agenttrust/api:1.0.0|{running_image['api']}|{restarts}|2026-10-21T05:00:00.123456789Z|false|0",
                     f"{ORD_ID}|agenttrust/orders:1.0.0|{running_image['orders']}|0|2026-10-21T05:00:00Z|true|137"]
            return subprocess.CompletedProcess(argv, 0, stdout="\n".join(lines))
        if argv[:3] == ["docker", "image", "inspect"]:
            tag_id = tag_ids.get(argv[-1])
            return subprocess.CompletedProcess(argv, 0 if tag_id else 1, stdout=tag_id or "", stderr="no such image")
        raise AssertionError(argv)

    run.calls = calls
    return run


def test_container_info_parses_and_detects_drift():
    runner = fake_runner(
        tag_ids={"agenttrust/api:1.0.0": "sha256:new", "agenttrust/orders:1.0.0": "sha256:o1"},
        running_image={"api": "sha256:old", "orders": "sha256:o1"},
        restarts=3,
    )
    info = containers.container_info(runner=runner)
    assert set(info) == {"api", "orders"}  # the row with a non-hex ID is dropped, never passed to argv
    assert info["api"].image_drifted and not info["orders"].image_drifted
    # Regression: the tag name comes from the container's config, not from `ps` (which shows an ID here).
    assert info["api"].image == "agenttrust/api:1.0.0"
    assert info["api"].restart_count == 3 and info["api"].started_at.microsecond == 123456
    assert info["orders"].oom_killed and info["orders"].exit_code == 137 and info["orders"].health is None
    inspect_argv = next(a for a in runner.calls if a[:2] == ["docker", "inspect"])
    assert "not-hex; rm" not in inspect_argv


def test_missing_tag_is_not_reported_as_drift():
    runner = fake_runner(tag_ids={}, running_image={"api": "sha256:x", "orders": "sha256:y"})
    assert not containers.container_info(runner=runner)["api"].image_drifted


def test_window_parsing_and_settle_window():
    assert reset.window_seconds("30s") == 30 and reset.window_seconds("1m") == 60
    with pytest.raises(ValueError):
        reset.window_seconds("1 minute")
    # Alert rules use 1m windows, so reset must wait out at least a full minute of clean samples.
    assert reset.settle_window() == "60s"


class Info:
    def __init__(self, state="running", drifted=False):
        self.state, self.image_drifted = state, drifted


def test_ensure_baseline_recreates_only_drifted_services(monkeypatch):
    compose_calls = []
    states = iter([{"api": Info(), "orders": Info(drifted=True)}, {"api": Info(), "orders": Info()}])
    monkeypatch.setattr(reset, "_compose", lambda *a, **kw: compose_calls.append((a, kw["env"]["API_VERSION"])))
    monkeypatch.setattr(reset, "container_info", lambda: next(states))
    monkeypatch.setattr(reset.deployer, "running_version", lambda service="api": "1.0.0")
    assert reset.ensure_baseline_containers("1.0.0") == {"recreated_for_drift": ["orders"]}
    assert compose_calls[0] == (("up", "-d", "--no-build", "--wait"), "1.0.0")
    # The api always gets a fresh process (in-process faults must not survive a reset)...
    assert compose_calls[1][0][-2:] == ("--force-recreate", "api") and "--no-deps" in compose_calls[1][0]
    # ...and drifted services are recreated on top.
    assert compose_calls[2][0][-2:] == ("--force-recreate", "orders")


def test_ensure_baseline_fails_loudly_when_baseline_unreachable(monkeypatch):
    monkeypatch.setattr(reset, "_compose", lambda *a, **kw: None)
    monkeypatch.setattr(reset, "container_info", lambda: {"api": Info(), "orders": Info(state="exited")})
    monkeypatch.setattr(reset.deployer, "running_version", lambda service="api": "1.1.0")
    with pytest.raises(RuntimeError) as exc:
        reset.ensure_baseline_containers("1.0.0")
    assert "orders: exited" in str(exc.value) and "api not on baseline" in str(exc.value)
