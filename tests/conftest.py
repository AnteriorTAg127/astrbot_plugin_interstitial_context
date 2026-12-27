"""Resolve the plugin package to the checkout containing these tests.

Tests import ``data.plugins.astrbot_plugin_interstitial_context`` so they can
share the host's AstrBot runtime; when running inside a separate worktree or
plugin checkout, point that package name at this directory instead.
"""

import sys
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent
HOST_ROOT = next(
    (parent for parent in PLUGIN_DIR.parents if (parent / "astrbot/core/__init__.py").is_file()),
    None,
)
if HOST_ROOT is not None and str(HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(HOST_ROOT))

PACKAGE = "data.plugins.astrbot_plugin_interstitial_context"
alias = type(sys)(PACKAGE)
alias.__path__ = [str(PLUGIN_DIR)]
alias.__package__ = PACKAGE
sys.modules[PACKAGE] = alias
