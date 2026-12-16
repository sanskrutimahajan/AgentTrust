"""Ground truth must not be reachable from service code."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_services_do_not_reference_ground_truth():
    for path in (ROOT / "services").rglob("*.py"):
        assert "ground_truth" not in path.read_text(), path


def test_ground_truth_not_in_service_images():
    # Docker build context is services/, so incidents/ can never be copied into an image.
    for dockerfile in (ROOT / "services").rglob("Dockerfile"):
        assert "incidents" not in dockerfile.read_text()
