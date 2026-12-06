"""Shared pytest configuration for the Concile test suite.

* Makes the repository root importable (also configured via ``pyproject.toml``).
* Gates tests that talk to real, locally installed provider CLIs behind an explicit
  opt-in so results never depend on the developer's machine, CLI versions or auth.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

_LIVE_ENV = "CONCILE_LIVE_TESTS"

# Tests that spawn real provider binaries (agy / opencode / pi) when they are installed.
_LIVE_TEST_NAMES = {
    "test_acp_live_protocol_conformance_handshake",
    "test_live_agy_acp_lean_profile_spawns_zero_child_mcp_servers",
    "test_pi_live_zero_token_get_state_and_models",
}


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--run-live",
        action="store_true",
        default=False,
        help=f"Run tests that talk to real provider CLIs (or set {_LIVE_ENV}=1).",
    )


def _live_enabled(config: pytest.Config) -> bool:
    if config.getoption("--run-live"):
        return True
    return (os.environ.get(_LIVE_ENV) or "").strip().lower() in {"1", "true", "yes"}


def pytest_collection_modifyitems(config: pytest.Config, items: list) -> None:
    for item in items:
        base_name = item.name.split("[", 1)[0]
        if base_name in _LIVE_TEST_NAMES:
            item.add_marker(pytest.mark.live)
    if _live_enabled(config):
        return
    skip_live = pytest.mark.skip(reason=f"live provider test (opt-in: --run-live or {_LIVE_ENV}=1)")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip_live)
