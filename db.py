"""
好感度数据 SQLite 存储层

管理用户好感度、昵称、最后活跃时间等数据的持久化存储。
"""

from datetime import UTC
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiosqlite

from astrbot.api import logger
from astrbot.core import sp
from astrbot.core.utils.astrbot_path import get_astrbot_data_path

_MISSING: Any = object()

# 数据库文件路径
DB_PATH = (
    Path(get_astrbot_data_path())
    / "plugin_data"
    / "astrbot_plugin_interstitial_context"
    / "affection.db"
)

# 建表 SQL
_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS affection (
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    nickname TEXT DEFAULT '',
    affection INTEGER DEFAULT 0,
    last_active TEXT,
    PRIMARY KEY (user_id, session_id)
);
"""

# 索引 SQL
_CREATE_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_affection_session_id ON affection(session_id);
"""

# session_info 表 SQL
_CREATE_SESSION_INFO_SQL = """
CREATE TABLE IF NOT EXISTS session_info (
    session_id TEXT PRIMARY KEY,
    session_name TEXT DEFAULT ''
);
"""

# freeze_list 表 SQL（用户屏蔽列表）
_CREATE_FREEZE_LIST_SQL = """
CREATE TABLE IF NOT EXISTS freeze_list (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    muted_by TEXT NOT NULL,
    mute_reason TEXT DEFAULT '',
    mute_start TEXT NOT NULL,
    mute_duration_minutes INTEGER NOT NULL,
    is_active INTEGER DEFAULT 1
);
"""

# freeze_list 索引 SQL（每条索引单独 execute，aiosqlite.execute 仅支持单语句）
_CREATE_FREEZE_LIST_INDEX_SESSION_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_freeze_list_session_id ON freeze_list(session_id);"
)
_CREATE_FREEZE_LIST_INDEX_USER_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_freeze_list_user_id ON freeze_list(user_id);"
)

# relationship 表 SQL（关系绑定）
_CREATE_RELATIONSHIP_SQL = """
CREATE TABLE IF NOT EXISTS relationship (
    user_id TEXT PRIMARY KEY,
    relation_type TEXT NOT NULL,
    relation_desc TEXT DEFAULT '',
    bound_by TEXT NOT NULL,
    bound_at TEXT NOT NULL
);
"""


class AffectionDB:
    """好感度数据库管理器"""

    def __init__(self):
        self._db_path = str(DB_PATH)
        self._initialized = False

    async def _ensure_initialized(self):
        """确保数据库已初始化"""
        if not self._initialized:
            await self.init_db()

    async def init_db(self):
        """创建表和索引，执行迁移"""
        if self._initialized:
            return

        # 确保目录存在
        DB_PATH.parent.mkdir(parents=True, exist_ok=True)

        async with aiosqlite.connect(self._db_path) as conn:
            await conn.execute(_CREATE_TABLE_SQL)
            await conn.execute(_CREATE_INDEX_SQL)
            await conn.execute(_CREATE_SESSION_INFO_SQL)
            await conn.execute(_CREATE_FREEZE_LIST_SQL)
            await conn.execute(_CREATE_FREEZE_LIST_INDEX_SESSION_SQL)
            await conn.execute(_CREATE_FREEZE_LIST_INDEX_USER_SQL)
            await conn.execute(_CREATE_RELATIONSHIP_SQL)
            await conn.commit()

        self._initialized = True
        logger.debug(f"[AffectionDB] 数据库初始化完成: {self._db_path}")

    async def get_affection(self, user_id: str, session_id: str) -> int:
        """获取好感度，不存在返回 0"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            cursor = await conn.execute(
                "SELECT affection FROM affection WHERE user_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def get_affection_or_none(self, user_id: str, session_id: str) -> int | None:
        """获取好感度，不存在返回 None（用于区分「无记录」与「好感度为 0」）"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            cursor = await conn.execute(
                "SELECT affection FROM affection WHERE user_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else None

    async def set_affection(
        self, user_id: str, session_id: str, value: int, nickname: str = ""
    ) -> int:
        """设置好感度（upsert），返回实际值"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            # 如果提供了昵称则更新，否则保留原昵称
            if nickname:
                await conn.execute(
                    """INSERT INTO affection (user_id, session_id, nickname, affection)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(user_id, session_id) DO UPDATE SET
                           affection = excluded.affection,
                           nickname = excluded.nickname""",
                    (user_id, session_id, nickname, value),
                )
            else:
                await conn.execute(
                    """INSERT INTO affection (user_id, session_id, nickname, affection)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(user_id, session_id) DO UPDATE SET
                           affection = excluded.affection""",
                    (user_id, session_id, nickname, value),
                )
            await conn.commit()
        return value

    async def set_affection_and_last_active(
        self, user_id: str, session_id: str, affection: int, time_str: str
    ) -> int:
        """原子写入好感度与最后活跃时间（同事务，失败一同回滚）。

        用于好感度衰减场景：避免 set_affection 成功而 update_last_active 失败时，
        下次按陈旧 last_active 再次衰减导致好感度过度衰减。
        """
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            await conn.execute(
                """INSERT INTO affection (user_id, session_id, nickname, affection, last_active)
                   VALUES (?, ?, '', ?, ?)
                   ON CONFLICT(user_id, session_id) DO UPDATE SET
                       affection = excluded.affection,
                       last_active = excluded.last_active""",
                (user_id, session_id, affection, time_str),
            )
            await conn.commit()
        return affection

    async def adjust_affection(
        self, user_id: str, session_id: str, delta: int, nickname: str = ""
    ) -> int:
        """调整好感度（增减），返回调整后的值"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            if nickname:
                await conn.execute(
                    """INSERT INTO affection (user_id, session_id, nickname, affection)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(user_id, session_id) DO UPDATE SET
                           affection = affection + excluded.affection,
                           nickname = excluded.nickname""",
                    (user_id, session_id, nickname, delta),
                )
            else:
                await conn.execute(
                    """INSERT INTO affection (user_id, session_id, nickname, affection)
                       VALUES (?, ?, ?, ?)
                       ON CONFLICT(user_id, session_id) DO UPDATE SET
                           affection = affection + excluded.affection""",
                    (user_id, session_id, nickname, delta),
                )
            await conn.commit()
            # 查询调整后的值
            cursor = await conn.execute(
                "SELECT affection FROM affection WHERE user_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def delete_affection(self, user_id: str, session_id: str) -> bool:
        """删除记录，返回是否成功删除"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            cursor = await conn.execute(
                "DELETE FROM affection WHERE user_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def upsert_nickname(
        self, user_id: str, session_id: str, nickname: str, affection_initial: int = 0
    ):
        """更新昵称（upsert），不存在则插入默认好感度"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            await conn.execute(
                """INSERT INTO affection (user_id, session_id, nickname, affection)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(user_id, session_id) DO UPDATE SET
                       nickname = excluded.nickname""",
                (user_id, session_id, nickname, affection_initial),
            )
            await conn.commit()

    async def update_last_active(
        self, user_id: str, session_id: str, time_str: str, affection_initial: int = 0
    ):
        """更新最后活跃时间"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            await conn.execute(
                """INSERT INTO affection (user_id, session_id, nickname, affection, last_active)
                   VALUES (?, ?, '', ?, ?)
                   ON CONFLICT(user_id, session_id) DO UPDATE SET
                       last_active = excluded.last_active""",
                (user_id, session_id, affection_initial, time_str),
            )
            await conn.commit()

    async def get_last_active(self, user_id: str, session_id: str) -> str | None:
        """获取最后活跃时间，不存在返回 None"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            cursor = await conn.execute(
                "SELECT last_active FROM affection WHERE user_id = ? AND session_id = ?",
                (user_id, session_id),
            )
            row = await cursor.fetchone()
            return row[0] if row else None

    async def list_by_user(self, user_id: str) -> list[dict]:
        """查询某用户所有会话的好感度"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT user_id, session_id, nickname, affection, last_active FROM affection WHERE user_id = ?",
                (user_id,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def list_by_session(self, session_id: str) -> list[dict]:
        """查询某会话所有用户的好感度（按好感度降序）"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT user_id, session_id, nickname, affection, last_active FROM affection WHERE session_id = ? ORDER BY affection DESC",
                (session_id,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_ranking(self, session_id: str, limit: int = 10) -> list[dict]:
        """获取某会话好感度排名前 N"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT user_id, session_id, nickname, affection, last_active FROM affection WHERE session_id = ? ORDER BY affection DESC LIMIT ?",
                (session_id, limit),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def _read_legacy_kv_rows(self, scope: str, scope_id: str) -> list[Any]:
        """Read legacy KV rows, isolating corrupt JSON values per key.

        ``range_get_async`` deserializes every value in the scope, so one corrupt
        JSON row aborts the whole call. Try the whole range first (fast path), then
        fall back to per-key reads via key enumeration when deserialization fails.
        """
        try:
            return await sp.range_get_async(scope, scope_id)
        except (ValueError, TypeError) as e:
            logger.warning(
                f"[AffectionDB] 批量读取 KV 失败，改为逐键读取以隔离坏值: {e}"
            )

        keys_async = getattr(sp, "keys_async", None)
        if callable(keys_async):
            keys = await keys_async(scope, scope_id)
        else:
            # Older hosts (4.30.5) have no keys_async and no public key-only
            # async query. Read preference keys with a raw SQL query on the
            # shared SQLite file so corrupt JSON values are never deserialized.
            db_path = getattr(sp.db_helper, "db_path", None)
            if db_path is None:
                raise
            await sp.flush()
            async with aiosqlite.connect(db_path) as conn:
                cursor = await conn.execute(
                    "SELECT key FROM preferences WHERE scope = ? AND scope_id = ?",
                    (scope, scope_id),
                )
                keys = [row[0] for row in await cursor.fetchall()]

        rows = []
        for key in keys:
            if not (key.startswith("affection:") or key.startswith("last_active:")):
                continue
            try:
                value = await sp.get_async(scope, scope_id, key, _MISSING)
            except (ValueError, TypeError) as read_error:
                logger.warning(
                    f"[AffectionDB] 无法读取 KV 值 key={key}，跳过: {read_error}"
                )
                continue
            if value is not _MISSING:
                rows.append(SimpleNamespace(key=key, value=value))
        return rows

    async def migrate_from_kv(self, kv_get_func, kv_delete_func):
        """从 AstrBot KV 存储（preferences 表）迁移数据到 SQLite

        AstrBot KV 存储结构：
            - 表名: preferences
            - 列: scope, scope_id, key, value (JSON: {"val": <actual>})
            - 插件数据: scope="plugin", scope_id="{author}/{name}"

        KV key 格式:
            - affection:{group_id}:{user_id}  (群聊)
            - affection:private:{user_id}     (私聊)
            - last_active:{group_id}:{user_id}
            - last_active:private:{user_id}
        """
        await self._ensure_initialized()

        # 迁移完成标记：成功后在事务内写标记表，重启后直接跳过，避免重复迁移覆盖期间新写入的数据。
        # 兼容历史版本遗留的 kv_migration_done 标记文件。
        marker_path = Path(self._db_path).parent / "kv_migration_done"
        if marker_path.exists():
            logger.info("[AffectionDB] KV 迁移已完成（标记文件存在），跳过")
            return
        async with aiosqlite.connect(self._db_path) as conn:
            cursor = await conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'kv_migration_done'"
            )
            if await cursor.fetchone():
                cursor = await conn.execute("SELECT 1 FROM kv_migration_done")
                if await cursor.fetchone():
                    logger.info("[AffectionDB] KV 迁移已完成（标记表存在），跳过")
                    return

        plugin_id = "anteriortag127/astrbot_plugin_interstitial_context"

        affection_data = {}
        keys_to_delete = []

        # 通过 shared_preferences 读取，确保写队列已 flush 且不绕过缓存/表结构。
        # 单条损坏的 JSON 值会在 range_get_async 内部抛 JSONDecodeError，
        # 逐键回退读取以隔离坏值，不影响其余好 key 的迁移。
        rows = await self._read_legacy_kv_rows("plugin", plugin_id)
        for row in rows:
            key = row.key
            actual_value = (
                row.value.get("val", row.value)
                if isinstance(row.value, dict)
                else row.value
            )
            if key.startswith("affection:"):
                parts = key[len("affection:") :]
                # 私聊: affection:private:{user_id} -> session_id="private:{user_id}", user_id={user_id}
                # 群聊: affection:{group_id}:{user_id} -> session_id={group_id}, user_id={user_id}
                if parts.startswith("private:"):
                    user_id = parts[len("private:") :]
                    session_id = f"private:{user_id}"
                else:
                    split_idx = parts.rfind(":")
                    if split_idx == -1:
                        logger.warning(f"[AffectionDB] 无法解析 KV key: {key}，跳过")
                        continue
                    session_id = parts[:split_idx]
                    user_id = parts[split_idx + 1 :]

                try:
                    affection_val = int(actual_value)
                except (ValueError, TypeError):
                    logger.warning(
                        f"[AffectionDB] 无法解析好感度值 key={key} value={actual_value}，跳过"
                    )
                    continue

                record = affection_data.setdefault((user_id, session_id), {})
                record["affection"] = affection_val
            else:
                parts = key[len("last_active:") :]
                if parts.startswith("private:"):
                    user_id = parts[len("private:") :]
                    session_id = f"private:{user_id}"
                else:
                    split_idx = parts.rfind(":")
                    if split_idx == -1:
                        logger.warning(f"[AffectionDB] 无法解析 KV key: {key}，跳过")
                        continue
                    session_id = parts[:split_idx]
                    user_id = parts[split_idx + 1 :]

                if actual_value is None or actual_value == "":
                    continue
                record = affection_data.setdefault((user_id, session_id), {})
                record["last_active"] = str(actual_value)

            # Only delete keys that were actually parsed and merged above.
            keys_to_delete.append(key)

        async with aiosqlite.connect(self._db_path) as conn:
            if affection_data:
                for (user_id, session_id), data in affection_data.items():
                    await conn.execute(
                        """INSERT INTO affection (user_id, session_id, nickname, affection, last_active)
                           VALUES (?, ?, '', ?, ?)
                           ON CONFLICT(user_id, session_id) DO UPDATE SET
                               affection = excluded.affection,
                               last_active = COALESCE(excluded.last_active, last_active)""",
                        (
                            user_id,
                            session_id,
                            data.get("affection", 0),
                            data.get("last_active"),
                        ),
                    )
            # Commit imported rows and the completion marker in one transaction:
            # a crash before commit leaves no marker so migration retries cleanly,
            # and a crash after commit cannot re-import stale KV over new SQLite rows.
            await conn.execute(
                """CREATE TABLE IF NOT EXISTS kv_migration_done (
                    id INTEGER PRIMARY KEY CHECK (id = 1)
                )"""
            )
            await conn.execute(
                "INSERT OR IGNORE INTO kv_migration_done (id) VALUES (1)"
            )
            await conn.commit()

        for key in keys_to_delete:
            try:
                await kv_delete_func(key)
            except Exception as e:
                logger.warning(f"[AffectionDB] 删除 KV key 失败: {key}, 错误: {e}")

        migrated_count = len(affection_data)
        logger.info(f"[AffectionDB] KV 迁移完成，共迁移 {migrated_count} 条记录")

    async def upsert_session_name(self, session_id: str, session_name: str):
        """更新会话名称（群名），不存在则插入"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            await conn.execute(
                """INSERT INTO session_info (session_id, session_name)
                   VALUES (?, ?)
                   ON CONFLICT(session_id) DO UPDATE SET
                       session_name = excluded.session_name""",
                (session_id, session_name),
            )
            await conn.commit()

    async def list_sessions(self) -> list[dict]:
        """获取所有不同的 session，包含名称"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """SELECT DISTINCT a.session_id,
                       COALESCE(s.session_name, '') as session_name
                   FROM affection a
                   LEFT JOIN session_info s ON a.session_id = s.session_id
                   ORDER BY a.session_id"""
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def list_users(self) -> list[dict]:
        """获取所有不同的用户（user_id + 最新昵称）"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """SELECT a.user_id,
                       (SELECT a2.nickname FROM affection a2
                        WHERE a2.user_id = a.user_id
                        ORDER BY a2.last_active IS NULL, a2.last_active DESC
                        LIMIT 1) as nickname
                   FROM affection a
                   GROUP BY a.user_id
                   ORDER BY a.user_id"""
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def close(self):
        """关闭数据库连接（aiosqlite 每次操作后自动关闭，此方法保留用于兼容）"""
        self._initialized = False
        logger.debug("[AffectionDB] 数据库连接已关闭")

    # ==================== 屏蔽管理（freeze_list） ====================

    async def add_mute(
        self,
        user_id: str,
        session_id: str,
        muted_by: str,
        mute_reason: str,
        duration_minutes: int,
    ) -> int:
        """添加屏蔽记录，返回记录 id。

        若该用户在该会话已有活跃屏蔽（is_active=1），则刷新其信息并返回原 id，
        避免重复调用产生多条活跃记录导致管理面板重复展示与 remove_mute(id) 漏清。
        """
        await self._ensure_initialized()
        from datetime import datetime

        mute_start = datetime.now(UTC).isoformat()
        async with aiosqlite.connect(self._db_path) as conn:
            existing_cursor = await conn.execute(
                "SELECT id FROM freeze_list WHERE user_id = ? AND session_id = ? AND is_active = 1",
                (user_id, session_id),
            )
            existing = await existing_cursor.fetchone()
            if existing:
                await conn.execute(
                    """UPDATE freeze_list
                       SET muted_by = ?, mute_reason = ?, mute_start = ?,
                           mute_duration_minutes = ?, is_active = 1
                       WHERE id = ?""",
                    (muted_by, mute_reason, mute_start, duration_minutes, existing[0]),
                )
                await conn.commit()
                return existing[0]
            cursor = await conn.execute(
                """INSERT INTO freeze_list
                       (user_id, session_id, muted_by, mute_reason, mute_start, mute_duration_minutes)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    user_id,
                    session_id,
                    muted_by,
                    mute_reason,
                    mute_start,
                    duration_minutes,
                ),
            )
            await conn.commit()
            return cursor.lastrowid

    async def remove_mute(self, mute_id: int) -> bool:
        """移除屏蔽记录（设为 inactive），返回是否成功"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            cursor = await conn.execute(
                "UPDATE freeze_list SET is_active = 0 WHERE id = ?",
                (mute_id,),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def get_active_mutes_by_session(self, session_id: str) -> list[dict]:
        """获取某会话中仍有效的屏蔽记录（is_active=1 且未过期）"""
        await self._ensure_initialized()
        from datetime import datetime

        now_ts = datetime.now(UTC).isoformat()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """SELECT id, user_id, session_id, muted_by, mute_reason,
                       mute_start, mute_duration_minutes, is_active
                   FROM freeze_list
                   WHERE session_id = ? AND is_active = 1
                     AND datetime(mute_start, '+' || mute_duration_minutes || ' minutes') > datetime(?)""",
                (session_id, now_ts),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def list_all_active_mutes(self) -> list[dict]:
        """获取所有仍有效的屏蔽记录（is_active=1 且未过期），用于管理面板"""
        await self._ensure_initialized()
        from datetime import datetime

        now_ts = datetime.now(UTC).isoformat()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """SELECT id, user_id, session_id, muted_by, mute_reason,
                       mute_start, mute_duration_minutes, is_active
                   FROM freeze_list
                   WHERE is_active = 1
                     AND datetime(mute_start, '+' || mute_duration_minutes || ' minutes') > datetime(?)
                   ORDER BY mute_start DESC""",
                (now_ts,),
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def check_muted(self, user_id: str, session_id: str) -> dict | None:
        """检查指定用户是否被屏蔽，返回记录 dict 或 None"""
        await self._ensure_initialized()
        from datetime import datetime

        now_ts = datetime.now(UTC).isoformat()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                """SELECT id, user_id, session_id, muted_by, mute_reason,
                       mute_start, mute_duration_minutes, is_active
                   FROM freeze_list
                   WHERE user_id = ? AND session_id = ? AND is_active = 1
                     AND datetime(mute_start, '+' || mute_duration_minutes || ' minutes') > datetime(?)
                   LIMIT 1""",
                (user_id, session_id, now_ts),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    # ==================== 关系绑定（relationship） ====================

    async def bind_relationship(
        self, user_id: str, relation_type: str, relation_desc: str, bound_by: str
    ) -> bool:
        """绑定用户关系（upsert），返回是否成功。

        已存在时仅更新 relation_type / relation_desc，保留原 bound_by / bound_at
        （原绑定者与绑定时间不被覆盖）；新建时写入传入的 bound_by 与当前时间。
        """
        await self._ensure_initialized()
        from datetime import datetime

        bound_at = datetime.now(UTC).isoformat()
        async with aiosqlite.connect(self._db_path) as conn:
            await conn.execute(
                """INSERT INTO relationship (user_id, relation_type, relation_desc, bound_by, bound_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(user_id) DO UPDATE SET
                       relation_type = excluded.relation_type,
                       relation_desc = excluded.relation_desc""",
                (user_id, relation_type, relation_desc, bound_by, bound_at),
            )
            await conn.commit()
            return True

    async def unbind_relationship(self, user_id: str) -> bool:
        """解绑用户关系，返回是否成功删除"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            cursor = await conn.execute(
                "DELETE FROM relationship WHERE user_id = ?",
                (user_id,),
            )
            await conn.commit()
            return cursor.rowcount > 0

    async def get_relationship(self, user_id: str) -> dict | None:
        """获取指定用户的关系记录，不存在返回 None"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT user_id, relation_type, relation_desc, bound_by, bound_at FROM relationship WHERE user_id = ?",
                (user_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_relationships(self) -> list[dict]:
        """获取所有关系记录"""
        await self._ensure_initialized()
        async with aiosqlite.connect(self._db_path) as conn:
            conn.row_factory = aiosqlite.Row
            cursor = await conn.execute(
                "SELECT user_id, relation_type, relation_desc, bound_by, bound_at FROM relationship ORDER BY bound_at DESC"
            )
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]
