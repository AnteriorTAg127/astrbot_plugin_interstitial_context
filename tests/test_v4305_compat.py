"""Regression tests for v4.30.5 compatibility and legacy KV -> SQLite migration."""

import ast
import sqlite3
import subprocess
from pathlib import Path

import aiosqlite
import pytest

from astrbot.core import sp
from conftest import find_astrbot_git_repo
from data.plugins.astrbot_plugin_interstitial_context import db as db_module
from data.plugins.astrbot_plugin_interstitial_context.main import (
    InterstitialContextPlugin,
)

PLUGIN_ID = "anteriortag127/astrbot_plugin_interstitial_context"
SETTINGS_SCOPE = "global"
RESOURCE_SCOPE = "global_resource_settings"
TESTS_DIR = Path(__file__).resolve().parent
PLUGIN_DIR = TESTS_DIR.parent


def _legacy_kv_keys(scope: str, scope_id: str) -> set[str]:
    """Read preference keys via raw SQL (compatible with AstrBot 4.28–4.30.5)."""
    with sqlite3.connect(sp.db_helper.db_path) as conn:
        cursor = conn.execute(
            "SELECT key FROM preferences WHERE scope = ? AND scope_id = ?",
            (scope, scope_id),
        )
        return {row[0] for row in cursor.fetchall()}


def _imported_names(tree: ast.Module, module_suffix: str) -> list[str]:
    """Return modules or names imported from modules ending with ``module_suffix``."""
    names = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(
                alias.name for alias in node.names if alias.name.endswith(module_suffix)
            )
        elif isinstance(node, ast.ImportFrom) and node.module:
            if node.module.endswith(module_suffix):
                names.extend(
                    f"{node.module}.{alias.name}" for alias in node.names
                )
    return names


def test_package_sources_avoid_v4305_missing_core_storage():
    """Every package source and test must avoid astrbot.core.storage on v4.30.5."""
    files = sorted(PLUGIN_DIR.rglob("*.py"))
    assert files, f"No Python sources under {PLUGIN_DIR}"
    bad = {
        str(path.relative_to(PLUGIN_DIR)): _imported_names(
            ast.parse(path.read_text(encoding="utf-8")), "astrbot.core.storage"
        )
        for path in files
        if _imported_names(
            ast.parse(path.read_text(encoding="utf-8")), "astrbot.core.storage"
        )
    }
    assert not bad, f"v4.30.5 lacks astrbot.core.storage; offending imports: {bad}"
    assert db_module.sp is sp


def test_import_scan_detects_nested_bad_import():
    """AST scan must catch bad imports inside functions, not just at module level."""
    nested_import = "def f():\n    from astrbot.core.storage import sp\n"
    assert _imported_names(
        ast.parse(nested_import), "astrbot.core.storage"
    ) == ["astrbot.core.storage.sp"]


def test_import_scan_detects_plain_import():
    """AST scan must catch ``import astrbot.core.storage`` as well as ImportFrom."""
    plain_import = (
        "import astrbot.core.storage\n"
        "def f():\n    import astrbot.core.storage as storage\n"
    )
    assert _imported_names(
        ast.parse(plain_import), "astrbot.core.storage"
    ) == ["astrbot.core.storage", "astrbot.core.storage"]


def test_host_core_exports_sp():
    """The shared sp instance must be reachable from astrbot.core on every version."""
    from astrbot.core import sp as core_sp
    from astrbot.core.utils.shared_preferences import SharedPreferences

    assert isinstance(core_sp, SharedPreferences)
    assert hasattr(core_sp, "range_get_async")


def test_v4305_core_exports_sp():
    """Verify v4.30.5's core/__init__.py exports sp and has no core/storage.py."""
    source_repo = find_astrbot_git_repo(PLUGIN_DIR)
    if source_repo is None:
        pytest.skip("No AstrBot git checkout with v4.30.5 tag found")

    def show(path: str) -> str:
        return subprocess.check_output(
            ["git", "-C", str(source_repo), "show", f"v4.30.5:{path}"],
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
        and any(
            isinstance(target, ast.Name) and target.id == "sp"
            for target in node.targets
        )
    ]
    assert sp_assignments == ["sp = SharedPreferences(db_helper=db_helper)"]
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "astrbot.core.utils.shared_preferences"
        and "SharedPreferences" in [alias.name for alias in node.names]
        for node in tree.body
    )


def test_metadata_declares_minimum_astrbot_version():
    """activate_llm_tool_async/deactivate_llm_tool_async require AstrBot 4.28+."""
    import yaml

    metadata = yaml.safe_load((PLUGIN_DIR / "metadata.yaml").read_text(encoding="utf-8"))
    assert metadata.get("astrbot_version") == ">=4.28"


@pytest.mark.asyncio
async def test_migration_merges_last_active_before_affection(tmp_path, monkeypatch):
    """Rowid order must not clobber last_active when affection rows follow it."""
    db_path = tmp_path / "affection.db"
    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    await sp.clear_async("plugin", PLUGIN_ID)
    try:
        # Legacy writer order: last_active inserted first, affection inserted later.
        await sp.put_async(
            "plugin",
            PLUGIN_ID,
            "last_active:10001:20001",
            "2026-01-01 12:00:00",
        )
        await sp.put_async("plugin", PLUGIN_ID, "affection:10001:20001", 42)
        await sp.put_async(
            "plugin", PLUGIN_ID, "last_active:private:30001", "2026-01-02 08:00:00"
        )
        await sp.put_async("plugin", PLUGIN_ID, "affection:private:30001", 7)
        await sp.put_async("plugin", PLUGIN_ID, "affection:bad_key", 5)
        await sp.put_async("plugin", PLUGIN_ID, "affection:10001:20002", "not_an_int")

        db = db_module.AffectionDB()
        deleted = []

        async def delete_kv(key):
            deleted.append(key)
            await sp.remove_async("plugin", PLUGIN_ID, key)

        await db.migrate_from_kv(None, delete_kv)

        assert await db.get_affection("20001", "10001") == 42
        assert await db.get_affection("30001", "private:30001") == 7
        async with aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "SELECT affection, last_active FROM affection WHERE user_id = ? AND session_id = ?",
                ("20001", "10001"),
            )
            assert await cursor.fetchone() == (42, "2026-01-01 12:00:00")
            cursor = await conn.execute(
                "SELECT affection, last_active FROM affection WHERE user_id = ? AND session_id = ?",
                ("30001", "private:30001"),
            )
            assert await cursor.fetchone() == (7, "2026-01-02 08:00:00")
            cursor = await conn.execute("SELECT 1 FROM kv_migration_done")
            assert await cursor.fetchone() == (1,)

        # Malformed/unparseable keys must not be deleted without migration.
        assert set(deleted) == {
            "last_active:10001:20001",
            "affection:10001:20001",
            "last_active:private:30001",
            "affection:private:30001",
        }
        remaining = await sp.range_get_async("plugin", PLUGIN_ID)
        assert {row.key for row in remaining} == {
            "affection:bad_key",
            "affection:10001:20002",
        }
    finally:
        await sp.clear_async("plugin", PLUGIN_ID)
        await sp.flush()


@pytest.mark.asyncio
async def test_migration_failure_does_not_block_startup(tmp_path, monkeypatch):
    """A plugin-level guard keeps startup hooks alive when KV migration fails."""
    monkeypatch.setattr(db_module, "DB_PATH", tmp_path / "affection.db")
    plugin = object.__new__(InterstitialContextPlugin)
    plugin.db = db_module.AffectionDB()

    async def broken_migration(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(plugin.db, "init_db", broken_migration)
    await plugin._migrate_legacy_kv()


@pytest.mark.asyncio
async def test_corrupt_json_value_does_not_stall_migration(tmp_path, monkeypatch):
    """One corrupt JSON preference must not block migrating healthy keys."""
    db_path = tmp_path / "affection.db"
    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    await sp.clear_async("plugin", PLUGIN_ID)
    try:
        await sp.put_async("plugin", PLUGIN_ID, "affection:10001:20001", 42)
        await sp.put_async(
            "plugin", PLUGIN_ID, "last_active:10001:20001", "2026-01-01 12:00:00"
        )
        await sp.put_async("plugin", PLUGIN_ID, "affection:private:30001", 7)
        await sp.put_async("plugin", PLUGIN_ID, "other_key", "keep")
        await sp.flush()

        # Inject raw invalid JSON into preferences.value as a legacy corrupt row.
        with sqlite3.connect(sp.db_helper.db_path) as conn:
            conn.execute(
                'INSERT INTO preferences (scope, scope_id, key, value, created_at, updated_at) '
                'VALUES (?, ?, ?, ?, datetime("now"), datetime("now"))',
                ("plugin", PLUGIN_ID, "bad_row", "{oops"),
            )
            conn.commit()
        sp.invalidate_cache()

        with pytest.raises(ValueError):
            await sp.range_get_async("plugin", PLUGIN_ID)

        db = db_module.AffectionDB()
        deleted = []

        async def delete_kv(key):
            deleted.append(key)
            await sp.remove_async("plugin", PLUGIN_ID, key)

        await db.migrate_from_kv(None, delete_kv)

        assert await db.get_affection("20001", "10001") == 42
        assert await db.get_affection("30001", "private:30001") == 7
        async with aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute(
                "SELECT affection, last_active FROM affection "
                "WHERE user_id = ? AND session_id = ?",
                ("20001", "10001"),
            )
            assert await cursor.fetchone() == (42, "2026-01-01 12:00:00")
            cursor = await conn.execute("SELECT 1 FROM kv_migration_done")
            assert await cursor.fetchone() == (1,)
        assert set(deleted) == {
            "affection:10001:20001",
            "last_active:10001:20001",
            "affection:private:30001",
        }
        assert _legacy_kv_keys("plugin", PLUGIN_ID) == {"bad_row", "other_key"}

        # A second startup must short-circuit on the marker without touching bad_row.
        await db.migrate_from_kv(None, delete_kv)
        assert len(deleted) == 3
        assert _legacy_kv_keys("plugin", PLUGIN_ID) == {"bad_row", "other_key"}
    finally:
        await sp.clear_async("plugin", PLUGIN_ID)
        await sp.flush()


@pytest.mark.asyncio
async def test_corrupt_json_startup_hook_still_syncs_tools(tmp_path, monkeypatch):
    """Startup hook must sync tools and write marker even with a corrupt KV row."""
    from astrbot.core.provider.func_tool_manager import FunctionToolManager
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

    await sp.put_async("plugin", PLUGIN_ID, "affection:10001:20001", 42)
    await sp.flush()
    with sqlite3.connect(sp.db_helper.db_path) as conn:
        conn.execute(
            'INSERT INTO preferences (scope, scope_id, key, value, created_at, updated_at) '
            'VALUES (?, ?, ?, ?, datetime("now"), datetime("now"))',
            ("plugin", PLUGIN_ID, "bad_row", "{oops"),
        )
        conn.commit()
    sp.invalidate_cache()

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
        async with aiosqlite.connect(db_path) as conn:
            cursor = await conn.execute("SELECT 1 FROM kv_migration_done")
            assert await cursor.fetchone() == (1,)
        assert _legacy_kv_keys("plugin", PLUGIN_ID) == {"bad_row"}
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
    finally:
        await sp.clear_async("plugin", PLUGIN_ID)
        await sp.clear_async(RESOURCE_SCOPE, "global")
        await sp.flush()
        if original is None:
            star_map.pop(module_path, None)
        else:
            star_map[module_path] = original


@pytest.mark.asyncio
async def test_startup_hook_migrates_legacy_kv_and_preserves_tool_switches(
    tmp_path, monkeypatch
):
    """on_plugin_loaded must migrate legacy KV affection and still sync tools."""
    from astrbot.core.provider.func_tool_manager import FunctionToolManager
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
        await sp.flush()
        if original is None:
            star_map.pop(module_path, None)
        else:
            star_map[module_path] = original
