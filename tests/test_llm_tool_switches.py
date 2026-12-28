"""Regression tests for LLM tool switch synchronization on AstrBot v4.30.5.

Run with the host AstrBot venv:
    .venv/bin/python -m pytest \
        data/plugins/astrbot_plugin_interstitial_context/tests/
"""

import asyncio
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import pytest

# Make the plugin importable as "data.plugins.astrbot_plugin_interstitial_context".
from conftest import find_astrbot_root

HOST_ROOT = find_astrbot_root(Path(__file__).resolve().parent)
if HOST_ROOT is None:
    pytest.skip("AstrBot checkout not found", allow_module_level=True)
if str(HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(HOST_ROOT))

from astrbot.core.provider.func_tool_manager import FunctionToolManager  # noqa: E402
from astrbot.core.resource_settings import SETTINGS_SCOPE, tool_ref  # noqa: E402
from astrbot.core.star.star import StarMetadata, star_map  # noqa: E402
from astrbot.core import sp  # noqa: E402
from data.plugins.astrbot_plugin_interstitial_context.main import (  # noqa: E402
    LLM_TOOL_SWITCHES,
    InterstitialContextPlugin,
)

MODULE_PATH = InterstitialContextPlugin.__module__
PLUGIN_ID = "anteriortag127/astrbot_plugin_interstitial_context"


@dataclass
class FakeConfig:
    values: dict

    def get(self, key, default=None):
        return self.values.get(key, default)


@dataclass
class FakeStarMetadata:
    activated: bool = True


class FakeContext:
    """Minimal context backed by the host's real FunctionToolManager."""

    def __init__(self, tool_mgr: FunctionToolManager, star_map_: dict):
        self._tool_mgr = tool_mgr
        self._star_map = star_map_

    def get_llm_tool_manager(self):
        return self._tool_mgr

    async def activate_llm_tool_async(self, name: str) -> bool:
        return await self._tool_mgr.activate_llm_tool_async(
            name, self._star_map
        )

    async def deactivate_llm_tool_async(self, name: str) -> bool:
        return await self._tool_mgr.deactivate_llm_tool_async(name)


async def _settings_snapshot() -> dict[str, dict]:
    """Mirror star_manager.load()'s settings read at the start of a load."""
    rows = await sp.range_get_async(SETTINGS_SCOPE, "global")
    return {
        row.key: row.value["val"]
        for row in rows
        if isinstance(row.value.get("val"), dict)
    }


def _apply_host_snapshot(tool_mgr: FunctionToolManager, settings: dict) -> None:
    """Mirror star_manager.load()'s final tool activation pass."""
    for tool in tool_mgr.func_list:
        scoped = settings.get(tool_ref(tool).key, {})
        if "enabled" in scoped:
            tool.active = scoped["enabled"]


async def _noop_async(self):
    return None


def _make_plugin(config: dict, tool_mgr: FunctionToolManager, star_map_: dict):
    plugin = object.__new__(InterstitialContextPlugin)
    plugin.config = FakeConfig(config)
    plugin.context = FakeContext(tool_mgr, star_map_)
    from data.plugins.astrbot_plugin_interstitial_context.db import AffectionDB

    plugin.db = AffectionDB()
    return plugin


@pytest.fixture
async def host_state(tmp_path, monkeypatch):
    """Isolated tool manager plus a real sp-backed settings scope."""
    from data.plugins.astrbot_plugin_interstitial_context import db as db_module

    monkeypatch.setattr(db_module, "DB_PATH", tmp_path / "affection.db")
    monkeypatch.setattr(
        InterstitialContextPlugin, "_migrate_legacy_kv", _noop_async
    )
    await sp.clear_async(SETTINGS_SCOPE, "global")
    original = star_map.get(MODULE_PATH)
    metadata = StarMetadata(
        name="astrbot_plugin_interstitial_context",
        author="AnteriorTAg127",
        module_path=MODULE_PATH,
        activated=True,
    )
    star_map[MODULE_PATH] = metadata
    tool_mgr = FunctionToolManager()
    star_map_ = {MODULE_PATH: metadata}
    for tool_name, _ in LLM_TOOL_SWITCHES:
        tool_mgr.func_list.append(
            tool_mgr.spec_to_func(
                tool_name,
                [],
                "test tool",
                lambda *args, **kwargs: None,
            )
        )
        tool_mgr.func_list[-1].handler_module_path = MODULE_PATH
    try:
        yield tool_mgr, star_map_
    finally:
        await sp.clear_async(SETTINGS_SCOPE, "global")
        if original is None:
            star_map.pop(MODULE_PATH, None)
        else:
            star_map[MODULE_PATH] = original


@pytest.mark.asyncio
async def test_off_then_on_then_reload_restores_both_tools(host_state):
    """H1: disabling then enabling a switch must survive a same-process reload."""
    tool_mgr, star_map_ = host_state
    config = {"enable_mute": False, "enable_relationship": False}

    # First load: switches off -> persistent deactivation.
    snapshot = await _settings_snapshot()
    await _make_plugin(config, tool_mgr, star_map_).sync_llm_tool_switches(
        star_map_[MODULE_PATH]
    )
    assert not tool_mgr.get_func("mute_user").active
    assert not tool_mgr.get_func("bind_relationship").active
    _apply_host_snapshot(tool_mgr, await _settings_snapshot())

    # User turns both switches on and reloads the plugin in the same process.
    config["enable_mute"] = True
    config["enable_relationship"] = True
    snapshot = await _settings_snapshot()
    assert all(
        snapshot[tool_ref(tool_mgr.get_func(name)).key]["enabled"] is False
        for name, _ in LLM_TOOL_SWITCHES
    ), "persisted False must be visible before reload"
    await _make_plugin(config, tool_mgr, star_map_).sync_llm_tool_switches(
        star_map_[MODULE_PATH]
    )
    # Host load() re-applies the snapshot written by activate_llm_tool_async.
    _apply_host_snapshot(tool_mgr, await _settings_snapshot())
    assert tool_mgr.get_func("mute_user").active
    assert tool_mgr.get_func("bind_relationship").active
    assert tool_mgr.get_func_desc_openai_style()


@pytest.mark.asyncio
async def test_on_then_off_then_reload_deactivates_both_tools(host_state):
    """Enabling then disabling must persist deactivation across reload."""
    tool_mgr, star_map_ = host_state
    config = {"enable_mute": True, "enable_relationship": True}
    await _make_plugin(config, tool_mgr, star_map_).sync_llm_tool_switches(
        star_map_[MODULE_PATH]
    )
    assert tool_mgr.get_func("mute_user").active

    config["enable_mute"] = False
    config["enable_relationship"] = False
    await _make_plugin(config, tool_mgr, star_map_).sync_llm_tool_switches(
        star_map_[MODULE_PATH]
    )
    _apply_host_snapshot(tool_mgr, await _settings_snapshot())
    assert not tool_mgr.get_func("mute_user").active
    assert not tool_mgr.get_func("bind_relationship").active
    assert not tool_mgr.get_func_desc_openai_style()


@pytest.mark.asyncio
async def test_independent_switches_do_not_interfere(host_state):
    """One switch must not change the other tool's persisted state."""
    tool_mgr, star_map_ = host_state
    config = {"enable_mute": False, "enable_relationship": True}
    await _make_plugin(config, tool_mgr, star_map_).sync_llm_tool_switches(
        star_map_[MODULE_PATH]
    )
    snapshot = await _settings_snapshot()
    assert snapshot[tool_ref(tool_mgr.get_func("mute_user")).key]["enabled"] is False
    assert (
        snapshot[tool_ref(tool_mgr.get_func("bind_relationship")).key]["enabled"]
        is True
    )
    assert not tool_mgr.get_func("mute_user").active
    assert tool_mgr.get_func("bind_relationship").active


@pytest.mark.asyncio
async def test_missing_tool_does_not_abort_sync(host_state):
    """A missing tool logs a warning and leaves other switches intact."""
    tool_mgr, star_map_ = host_state
    tool_mgr.func_list = [tool_mgr.get_func("mute_user")]
    config = {"enable_mute": False, "enable_relationship": False}
    await _make_plugin(config, tool_mgr, star_map_).sync_llm_tool_switches(
        star_map_[MODULE_PATH]
    )
    snapshot = await _settings_snapshot()
    assert snapshot[tool_ref(tool_mgr.get_func("mute_user")).key]["enabled"] is False
    assert not tool_mgr.get_func("mute_user").active


@pytest.mark.asyncio
async def test_other_plugin_loaded_event_is_ignored(host_state):
    """on_plugin_loaded must only reconcile this plugin's own tools."""
    tool_mgr, star_map_ = host_state
    config = {"enable_mute": False, "enable_relationship": False}
    await _make_plugin(config, tool_mgr, star_map_).sync_llm_tool_switches(
        StarMetadata(module_path="data.plugins.some_other_plugin.main")
    )
    assert await _settings_snapshot() == {}
    assert tool_mgr.get_func("mute_user").active
