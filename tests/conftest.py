"""Isolate AstrBot's shared preferences store and load the local plugin package.

Tests import ``data.plugins.astrbot_plugin_interstitial_context`` so they can
share the host's AstrBot runtime. When running inside a separate worktree or
plugin checkout, point that package name at this directory instead.
"""

import asyncio
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent
HOST_ROOT = next(
    (
        parent
        for parent in PLUGIN_DIR.parents
        if (parent / "astrbot/core/__init__.py").is_file()
    ),
    None,
)
if HOST_ROOT is not None and str(HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(HOST_ROOT))

PACKAGE = "data.plugins.astrbot_plugin_interstitial_context"
alias = type(sys)(PACKAGE)
alias.__path__ = [str(PLUGIN_DIR)]
alias.__package__ = PACKAGE
sys.modules[PACKAGE] = alias

# Redirect sp's SQLite/JSON files to a scratch root before astrbot.core.storage
# is imported, so tests never clear or mutate a real AstrBot instance's data.
_TEST_ROOT = TemporaryDirectory(prefix="astrbot-interstitial-test-")
_TEST_ENV = {"ASTRBOT_ROOT": _TEST_ROOT.name}
_OLD_ENV = {key: os.environ.get(key) for key in _TEST_ENV}
os.environ.update(_TEST_ENV)


def pytest_configure(config):
    """Register cleanup for the isolated test data root."""
    config.add_cleanup(_cleanup)


def _cleanup():
    from astrbot.core import sp

    try:
        asyncio.run(sp.close())
    except RuntimeError:
        pass
    for key, value in _OLD_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    _TEST_ROOT.cleanup()
