import httpx
import pytest

from incidents import config


@pytest.fixture(scope="session", autouse=True)
def require_stack():
    try:
        httpx.get(f"{config.API_URL}/health", timeout=2).raise_for_status()
        httpx.get(f"{config.PROMETHEUS_URL}/-/ready", timeout=2).raise_for_status()
    except httpx.HTTPError as exc:
        pytest.fail(f"Integration tests need the running stack (./scripts/setup.sh): {exc}", pytrace=False)
