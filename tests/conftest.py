"""Isolate AstrBot's shared preferences store and load the local plugin package.

Tests import ``data.plugins.astrbot_plugin_interstitial_context`` so they can
share the host's AstrBot runtime. When running inside a separate worktree or
plugin checkout, point that package name at this directory instead.
"""

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent


def find_astrbot_root(start: Path) -> Path | None:
    """Return an AstrBot source checkout usable by the tests.

    Checks ancestor directories first, then an importable ``astrbot`` package
    (which covers editable installs and installed wheels), and finally the
    standard host checkout for this development environment.
    """
    for parent in (start, *start.parents):
        if (parent / "astrbot/core/__init__.py").is_file():
            return parent
    try:
        import astrbot
    except ImportError:
        pass
    else:
        if astrbot.__file__:
            package_root = Path(astrbot.__file__).resolve().parent
            if (package_root / "core/__init__.py").is_file():
                return package_root.parent
    fallback = Path.home() / "dsh/python/astrbot/AstrBot"
    if (fallback / "astrbot/core/__init__.py").is_file():
        return fallback
    return None


def find_astrbot_git_repo(start: Path) -> Path | None:
    """Return the nearest AstrBot git checkout with a usable release tag."""
    candidates = []
    for parent in (start, *start.parents):
        try:
            git_root = subprocess.check_output(
                ["git", "-C", str(parent), "rev-parse", "--show-toplevel"],
                stderr=subprocess.DEVNULL,
                text=True,
            ).strip()
        except (OSError, subprocess.CalledProcessError):
            continue
        if git_root:
            candidates.append(Path(git_root))
    for candidate in candidates:
        if not (candidate / "astrbot/core/__init__.py").is_file():
            continue
        result = subprocess.run(
            ["git", "-C", str(candidate), "cat-file", "-e", "v4.30.5"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if result.returncode == 0:
            return candidate
    # A shallow /tmp export may have no host git checkout at all; check the
    # standard host location relative to the current user's home directory.
    fallback = Path.home() / "dsh/python/astrbot/AstrBot"
    if (fallback / "astrbot/core/__init__.py").is_file() and subprocess.run(
        ["git", "-C", str(fallback), "cat-file", "-e", "v4.30.5"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ).returncode == 0:
        return fallback
    return None


HOST_ROOT = find_astrbot_root(TESTS_DIR)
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
    except Exception:
        pass
    for key, value in _OLD_ENV.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value
    _TEST_ROOT.cleanup()
