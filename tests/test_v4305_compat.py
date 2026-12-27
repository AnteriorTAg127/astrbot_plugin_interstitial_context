"""Regression tests for v4.30.5 compatibility and legacy KV -> SQLite migration."""

import ast
import subprocess
from pathlib import Path

import aiosqlite
import pytest

from astrbot.core import sp
from data.plugins.astrbot_plugin_interstitial_context import db as db_module
from data.plugins.astrbot_plugin_interstitial_context.main import (
    InterstitialContextPlugin,
)

PLUGIN_ID = "anteriortag127/astrbot_plugin_interstitial_context"
SETTINGS_SCOPE = "global"


def test_host_core_exports_sp():
    """The shared sp instance must be reachable from astrbot.core on every version."""
    from astrbot.core import sp as core_sp
    from astrbot.core.utils.shared_preferences import SharedPreferences

    assert isinstance(core_sp, SharedPreferences)
    assert hasattr(core_sp, "range_get_async")


def test_db_imports_sp_from_astrbot_core():
    """db.py must avoid astrbot.core.storage, which release v4.30.5 lacks."""
    source = Path(db_module.__file__).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports = [
        module
        for node in tree.body
        if isinstance(node, ast.ImportFrom)
        for module in [node.module]
        if module and module.endswith("storage") and "sp" in node.names
    ]
    assert not imports, f"db.py imports sp from {imports}"
    assert db_module.sp is sp


def test_v4305_core_exports_sp():
    """Verify v4.30.5's core/__init__.py exports sp and has no core/storage.py."""
    host_root = Path(__file__).resolve().parents[5]
    show = lambda path: subprocess.check_output(  # noqa: E731
        ["git", "-C", str(host_root), "show", f"v4.30.5:{path}"],
        text=True,
    )
    core_init = show("astrbot/core/__init__.py")
    with pytest.raises(subprocess.CalledProcessError):
        show("astrbot/core/storage.py")
    tree = ast.parse(core_init)
    sp_assignments = [
        ast.unparse(node)
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == "sp" for target in node.targets)
    ]
    assert sp_assignments == ["sp = SharedPreferences(db_helper=db_helper)"]
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "astrbot.core.utils.shared_preferences"
        and "SharedPreferences" in [alias.name for alias in node.names]
        for node in tree.body
    )


@pytest.mark.asyncio
async def test_startup_hook_migrates_legacy_kv_and_preserves_tool_switches(
    tmp_path, monkeypatch
):
    """on_plugin_loaded must migrate legacy KV affection and still sync tools."""
    from astrbot.core.provider.func_tool_manager import FunctionToolManager
    from astrbot.core.resource_settings import SETTINGS_SCOPE as RESOURCE_SCOPE
    from astrbot.core.resource_settings import tool_ref
    from astrbot.core.star.star import StarMetadata, star_map
    from data.plugins.astrbot_plugin_interstitial_context.main import LLM_TOOL_SWITCHES

    db_path = tmp_path / "affection.db"
    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    await sp.clear_async("plugin", PLUGIN_ID)
    await sp.clear_async(RESOURCE_SCOPE, "global")
    module_path = InterstitialContextPlugin.__module__
    original = star_map.get(module_path)
    metadata = StarMetadata(
        name="astrbot_plugin_interstitial_context",
        author="AnteriorTAg127",
        module_path=module_path,
        activated=True,
    )
    star_map[module_path] = metadata

    await sp.put_async(
        "plugin", PLUGIN_ID, "affection:10001:20001", 42
    )
    await sp.put_async(
        "plugin",
        PLUGIN_ID,
        "last_active:10001:20001",
        "2026-01-01 12:00:00",
    )
    await sp.put_async("plugin", PLUGIN_ID, "affection:private:30001", 7)
    await sp.put_async("plugin", PLUGIN_ID, "other_key", "keep")

    class FakeContext:
        def __init__(self, tool_mgr):
            self.tool_mgr = tool_mgr

        async def activate_llm_tool_async(self, name):
            return await self.tool_mgr.activate_llm_tool_async(
                name, {module_path: metadata}
            )

        async def deactivate_llm_tool_async(self, name):
            return await self.tool_mgr.deactivate_llm_tool_async(name)

    tool_mgr = FunctionToolManager()
    for tool_name, _ in LLM_TOOL_SWITCHES:
        tool = tool_mgr.spec_to_func(
            tool_name, [], "test tool", lambda *args, **kwargs: None
        )
        tool.handler_module_path = module_path
        tool_mgr.func_list.append(tool)

    plugin = object.__new__(InterstitialContextPlugin)
    plugin.config = {"enable_mute": False, "enable_relationship": True}
    plugin.context = FakeContext(tool_mgr)
    plugin.db = db_module.AffectionDB()
    plugin.plugin_id = PLUGIN_ID

    try:
        await plugin.sync_llm_tool_switches(metadata)

        assert await plugin.db.get_affection("20001", "10001") == 42
        assert await plugin.db.get_affection("30001", "private:30001") == 7
        async with aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "SELECT last_active FROM affection WHERE user_id = ? AND session_id = ?",
                ("20001", "10001"),
            )
            assert (await cursor.fetchone())[0] == "2026-01-01 12:00:00"
            cursor = await conn.execute("SELECT 1 FROM kv_migration_done")
            assert await cursor.fetchone() == (1,)

        remaining = await sp.range_get_async("plugin", PLUGIN_ID)
        assert {row.key for row in remaining} == {"other_key"}
        settings = await sp.range_get_async(RESOURCE_SCOPE, "global")
        tool_states = {
            row.key: row.value["val"]["enabled"]
            for row in settings
            if isinstance(row.value.get("val"), dict)
            and "enabled" in row.value["val"]
        }
        assert tool_states == {
            tool_ref(tool_mgr.get_func("mute_user")).key: False,
            tool_ref(tool_mgr.get_func("bind_relationship")).key: True,
        }

        # A second startup must not re-import stale KV over newer SQLite values.
        await plugin.db.set_affection("20001", "10001", 99)
        await sp.put_async("plugin", PLUGIN_ID, "affection:10001:20001", 1)
        await plugin.sync_llm_tool_switches(metadata)
        assert await plugin.db.get_affection("20001", "10001") == 99
    finally:
        await sp.clear_async("plugin", PLUGIN_ID)
        await sp.clear_async(RESOURCE_SCOPE, "global")
        if original is None:
            star_map.pop(module_path, None)
        else:
            star_map[module_path] = original
