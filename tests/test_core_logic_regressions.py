"""Regression tests for the same-origin core logic fixes.

Run with the host AstrBot venv:
    .venv/bin/python -m pytest \
        data/plugins/astrbot_plugin_interstitial_context/tests/
"""

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

# Make the plugin importable as "data.plugins.astrbot_plugin_interstitial_context".
from conftest import find_astrbot_root

HOST_ROOT = find_astrbot_root(Path(__file__).resolve().parent)
if HOST_ROOT is None:
    pytest.skip("AstrBot checkout not found", allow_module_level=True)
if str(HOST_ROOT) not in sys.path:
    sys.path.insert(0, str(HOST_ROOT))

from data.plugins.astrbot_plugin_interstitial_context import (  # noqa: E402
    db as db_module,
)
from data.plugins.astrbot_plugin_interstitial_context.db import AffectionDB  # noqa: E402
from data.plugins.astrbot_plugin_interstitial_context.injector import (  # noqa: E402
    Injector,
)
from data.plugins.astrbot_plugin_interstitial_context.main import (  # noqa: E402
    InterstitialContextPlugin,
)
from data.plugins.astrbot_plugin_interstitial_context.utils import (  # noqa: E402
    strip_affection_tags_from_content,
)

MODULE_PATH = InterstitialContextPlugin.__module__


class FakeConfig(dict):
    def get(self, key, default=None):
        return super().get(key, default)


@pytest.fixture
async def affection_db(tmp_path, monkeypatch):
    """AffectionDB backed by an isolated temporary SQLite file."""
    db_path = tmp_path / "affection.db"
    monkeypatch.setattr(db_module, "DB_PATH", db_path)
    db = AffectionDB()
    db._db_path = str(db_path)
    await db.init_db()
    return db


def _make_injector(db, config=None):
    plugin = SimpleNamespace(
        db=db,
        config=FakeConfig(config or {}),
        __class__=type("FakePlugin", (), {"__module__": MODULE_PATH}),
    )
    return Injector(plugin)


@pytest.mark.asyncio
async def test_strip_tags_from_assistant_history_str_and_parts():
    """Residual tags in historical assistant messages must be removed."""
    str_ctx = {
        "role": "assistant",
        "content": "好的<affection>+3</affection> 继续聊天",
    }
    parts_ctx = {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "回复 <AFFECTION> -2 </affection>"},
            {"type": "text", "text": " <affection>+5</affection>"},
        ],
    }
    user_ctx = {"role": "user", "content": "你好 <affection>+10</affection>"}
    req = SimpleNamespace(
        prompt="<affection>+7</affection> 在吗",
        contexts=[str_ctx, parts_ctx, user_ctx],
    )
    _make_injector(None)._strip_user_affection_tags(req)

    assert req.prompt == "在吗"
    assert str_ctx["content"] == "好的 继续聊天"
    assert parts_ctx["content"] == [
        {"type": "text", "text": "回复"},
        {"type": "text", "text": ""},
    ]
    assert user_ctx["content"] == "你好"


def test_strip_tags_from_content_leaves_clean_input_untouched():
    """Untagged content must not be copied or mutated."""
    content = [{"type": "text", "text": "hello"}, {"type": "image_url", "image_url": "x"}]
    cleaned, changed = strip_affection_tags_from_content(content)
    assert changed is False
    assert cleaned is content


@pytest.mark.asyncio
async def test_concurrent_decay_does_not_double_apply(affection_db):
    """Concurrent requests for one user/session must decay once, not twice."""
    old = (datetime.now() - timedelta(hours=100)).isoformat()
    await affection_db.set_affection_and_last_active("u1", "g1", 50, old)
    injector = _make_injector(
        affection_db,
        {
            "enable_decay": True,
            "decay_timeout": 48.0,
            "decay_rate": 1.0,
            "decay_floor": -100,
            "affection_min": -100,
            "affection_max": 100,
        },
    )

    results = await asyncio.gather(
        injector._apply_decay_and_activity("u1", "g1"),
        injector._apply_decay_and_activity("u1", "g1"),
        injector._apply_decay_and_activity("u1", "g1"),
    )
    # 50 - (100 - 48) * 1.0 = -2, applied once rather than three times.
    assert results == [-2, -2, -2]
    assert await affection_db.get_affection("u1", "g1") == -2


@pytest.mark.asyncio
async def test_kv_migration_marker_is_committed_with_rows(affection_db, monkeypatch):
    """A crash before KV deletion must not re-import stale rows over newer SQLite data."""
    kv_rows = [
        SimpleNamespace(
            key="affection:g1:u1",
            value={"val": 10},
        ),
        SimpleNamespace(
            key="last_active:g1:u1",
            value={"val": "2020-01-01T00:00:00"},
        ),
    ]
    deleted = []

    async def fake_range_get(scope, scope_id):
        return kv_rows

    async def fake_delete(key):
        deleted.append(key)
        # Simulate a crash right after the SQLite commit but before KV deletion.
        raise RuntimeError("simulated crash before KV deletion")

    monkeypatch.setattr(db_module.sp, "range_get_async", fake_range_get)
    await affection_db.migrate_from_kv(fake_range_get, fake_delete)

    assert await affection_db.get_affection("u1", "g1") == 10
    assert len(deleted) == 2

    # New SQLite data is written after the crash; stale KV still exists.
    await affection_db.set_affection("u1", "g1", 99)

    async def fake_delete_ok(key):
        deleted.append(key)

    await affection_db.migrate_from_kv(fake_range_get, fake_delete_ok)
    assert await affection_db.get_affection("u1", "g1") == 99


@pytest.mark.asyncio
async def test_kv_migration_marker_table_skips_reimport(affection_db, monkeypatch):
    """Once the marker table row is committed, migration is skipped."""
    kv_rows = [SimpleNamespace(key="affection:g1:u1", value={"val": 10})]
    calls = []

    async def fake_range_get(scope, scope_id):
        calls.append((scope, scope_id))
        return kv_rows

    async def fake_delete(key):
        return None

    monkeypatch.setattr(db_module.sp, "range_get_async", fake_range_get)
    await affection_db.migrate_from_kv(fake_range_get, fake_delete)
    assert len(calls) == 1

    await affection_db.set_affection("u1", "g1", 99)
    await affection_db.migrate_from_kv(fake_range_get, fake_delete)
    assert len(calls) == 1
    assert await affection_db.get_affection("u1", "g1") == 99


@pytest.mark.asyncio
async def test_kv_migration_legacy_marker_file_is_respected(affection_db, tmp_path, monkeypatch):
    """Existing kv_migration_done marker files from older versions still short-circuit."""
    (tmp_path / "kv_migration_done").touch()
    calls = []

    async def fake_range_get(scope, scope_id):
        calls.append((scope, scope_id))
        return []

    await affection_db.migrate_from_kv(fake_range_get, fake_range_get)
    assert calls == []
