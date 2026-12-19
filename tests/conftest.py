"""Shared pytest configuration for full-mode regression tests and default-feature tests."""

import pytest


@pytest.fixture(autouse=True)
def _feature_mode(monkeypatch, request):
    """Keep legacy tests exercising full mode unless marked with default_features."""
    # Individual switches override the preset, even when it is explicitly "full".
    for key in (
        "PM_ENABLE_DEVOPS", "PM_ENABLE_QA", "PM_ENABLE_SECURITY",
        "PM_ENABLE_DOCS", "PM_ENABLE_WORK_ORDERS",
    ):
        monkeypatch.delenv(key, raising=False)
    if request.node.get_closest_marker("default_features"):
        monkeypatch.delenv("PM_FEATURES_PRESET", raising=False)
    else:
        monkeypatch.setenv("PM_FEATURES_PRESET", "full")
