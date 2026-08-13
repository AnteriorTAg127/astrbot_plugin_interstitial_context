"""Web API：13 个 handler + register() 注册入口

v1.5.4 模块拆分：从 main.py 迁出的 Web API handler。register_web_api 只接收普通可调用对象，
不走 star_map 分发，可安全移出主模块。路由/方法/desc 与 v1.5.3 完全一致。
"""

from quart import jsonify, request

from astrbot.api import logger

from . import utils

PLUGIN_NAME = utils.PLUGIN_NAME  # 单一来源（见 utils.py），改名只需改一处


class WebApiService:
    def __init__(self, p):
        self.p = p

    def register(self):
        """注册全部 Web API（bridge 只支持 GET/POST，update 和 delete 用独立路径）"""
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/affections", self._api_affections, ["GET"], "查询好感度"
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/affections",
            self._api_affections_create,
            ["POST"],
            "添加好感度",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/affections/update",
            self._api_affections_update,
            ["POST"],
            "修改好感度",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/affections/delete",
            self._api_affections_delete,
            ["GET"],
            "删除好感度",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/sessions",
            self._api_sessions,
            ["GET"],
            "获取会话列表",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/users",
            self._api_users,
            ["GET"],
            "获取用户列表",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/freeze_list",
            self._api_freeze_list,
            ["GET"],
            "查询屏蔽列表",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/freeze_list/add",
            self._api_freeze_list_add,
            ["POST"],
            "添加屏蔽",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/freeze_list/remove",
            self._api_freeze_list_remove,
            ["POST"],
            "解除屏蔽",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/relationships",
            self._api_relationships,
            ["GET"],
            "查询关系列表",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/relationships/add",
            self._api_relationships_add,
            ["POST"],
            "添加关系",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/relationships/unbind",
            self._api_relationships_unbind,
            ["POST"],
            "解绑关系",
        )
        self.p.context.register_web_api(
            f"/{PLUGIN_NAME}/relationship-types",
            self._api_relationship_types,
            ["GET"],
            "获取预设关系类型",
        )

    async def _api_affections(self):
        """GET 查询好感度"""
        user_id = request.args.get("user_id", "")
        session_id = request.args.get("session_id", "")
        try:
            if user_id and session_id:
                affection = await self.p.db.get_affection(user_id, session_id)
                return jsonify(
                    {
                        "ok": True,
                        "data": {
                            "user_id": user_id,
                            "session_id": session_id,
                            "affection": affection,
                        },
                    }
                )
            elif user_id:
                records = await self.p.db.list_by_user(user_id)
            elif session_id:
                records = await self.p.db.list_by_session(session_id)
            else:
                return jsonify(
                    {"ok": False, "error": "需要提供 user_id 或 session_id"}
                ), 400
            # 为每条记录附加级别
            for r in records:
                r["level"] = utils.match_affection_rule(self.p.config, r["affection"])
            return jsonify({"ok": True, "data": records})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 查询失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_affections_create(self):
        """POST 添加好感度记录"""
        try:
            data = await request.get_json(silent=True) or {}
        except Exception as e:
            logger.warning(f"[InterstitialContext] API 解析 JSON 失败: {e}")
            return jsonify({"ok": False, "error": "请求体必须是合法 JSON"}), 400
        user_id = data.get("user_id", "")
        session_id = data.get("session_id", "")
        affection = data.get("affection", 0)
        nickname = data.get("nickname", "")
        if not user_id or not session_id:
            return jsonify(
                {"ok": False, "error": "user_id 和 session_id 不能为空"}
            ), 400
        try:
            affection = int(affection)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "affection 必须是整数"}), 400
        try:
            value = await self.p.db.set_affection(
                user_id, session_id, affection, nickname
            )
            return jsonify({"ok": True, "data": {"affection": value}})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 添加失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_affections_update(self):
        """PUT 修改好感度"""
        try:
            data = await request.get_json(silent=True) or {}
        except Exception as e:
            logger.warning(f"[InterstitialContext] API 解析 JSON 失败: {e}")
            return jsonify({"ok": False, "error": "请求体必须是合法 JSON"}), 400
        user_id = data.get("user_id", "")
        session_id = data.get("session_id", "")
        affection = data.get("affection")
        nickname = data.get("nickname", "")
        if not user_id or not session_id or affection is None:
            return jsonify(
                {"ok": False, "error": "user_id、session_id 和 affection 不能为空"}
            ), 400
        try:
            affection = int(affection)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "affection 必须是整数"}), 400
        try:
            value = await self.p.db.set_affection(
                user_id, session_id, affection, nickname
            )
            return jsonify({"ok": True, "data": {"affection": value}})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 修改失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_affections_delete(self):
        """DELETE 删除好感度记录"""
        user_id = request.args.get("user_id", "")
        session_id = request.args.get("session_id", "")
        if not user_id or not session_id:
            return jsonify(
                {"ok": False, "error": "user_id 和 session_id 不能为空"}
            ), 400
        try:
            ok = await self.p.db.delete_affection(user_id, session_id)
            return jsonify({"ok": ok})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 删除失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_sessions(self):
        """GET 获取所有会话ID列表"""
        try:
            sessions = await self.p.db.list_sessions()
            return jsonify({"ok": True, "data": sessions})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 获取会话列表失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_users(self):
        """GET 获取所有用户列表"""
        try:
            users = await self.p.db.list_users()
            return jsonify({"ok": True, "data": users})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 获取用户列表失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    # ==================== Web API（屏蔽 & 关系） ====================

    async def _api_freeze_list(self):
        """GET 查询屏蔽列表（不传 session_id 时返回所有有效屏蔽，供管理面板使用）"""
        session_id = request.args.get("session_id", "")
        try:
            if session_id:
                records = await self.p.db.get_active_mutes_by_session(session_id)
            else:
                records = await self.p.db.list_all_active_mutes()
            return jsonify({"ok": True, "data": records})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 查询屏蔽列表失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_freeze_list_remove(self):
        """POST 解除屏蔽"""
        try:
            data = await request.get_json(silent=True) or {}
        except Exception as e:
            logger.warning(f"[InterstitialContext] API 解析 JSON 失败: {e}")
            return jsonify({"ok": False, "error": "请求体必须是合法 JSON"}), 400
        mute_id = data.get("id")
        if not mute_id:
            return jsonify({"ok": False, "error": "需要提供 id"}), 400
        try:
            mute_id = int(mute_id)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "id 必须是整数"}), 400
        try:
            ok = await self.p.db.remove_mute(mute_id)
            return jsonify({"ok": ok})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 解除屏蔽失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_freeze_list_add(self):
        """POST 添加屏蔽"""
        try:
            data = await request.get_json(silent=True) or {}
        except Exception as e:
            logger.warning(f"[InterstitialContext] API 解析 JSON 失败: {e}")
            return jsonify({"ok": False, "error": "请求体必须是合法 JSON"}), 400
        user_id = data.get("user_id", "")
        session_id = data.get("session_id", "")
        duration_minutes = data.get("duration_minutes", 60)
        reason = data.get("reason", "")
        muted_by = data.get("muted_by", "admin")
        if not user_id or not session_id:
            return jsonify(
                {"ok": False, "error": "user_id 和 session_id 不能为空"}
            ), 400
        try:
            duration_minutes = int(duration_minutes)
        except (TypeError, ValueError):
            return jsonify({"ok": False, "error": "duration_minutes 必须是整数"}), 400
        if duration_minutes <= 0:
            return jsonify({"ok": False, "error": "duration_minutes 必须大于 0"}), 400
        if duration_minutes > 10080:
            return jsonify(
                {"ok": False, "error": "屏蔽时长不能超过 7 天（10080 分钟）"}
            ), 400
        try:
            mute_id = await self.p.db.add_mute(
                user_id=user_id,
                session_id=session_id,
                muted_by=muted_by,
                mute_reason=reason,
                duration_minutes=duration_minutes,
            )
            return jsonify({"ok": True, "data": {"id": mute_id}})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 添加屏蔽失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_relationships(self):
        """GET 查询关系列表"""
        try:
            records = await self.p.db.list_relationships()
            return jsonify({"ok": True, "data": records})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 查询关系列表失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_relationships_add(self):
        """POST 添加/编辑关系"""
        try:
            data = await request.get_json(silent=True) or {}
        except Exception as e:
            logger.warning(f"[InterstitialContext] API 解析 JSON 失败: {e}")
            return jsonify({"ok": False, "error": "请求体必须是合法 JSON"}), 400
        user_id = data.get("user_id", "")
        relation_type = data.get("relation_type", "")
        relation_desc = data.get("relation_desc", "")
        bound_by = data.get("bound_by", "admin")
        if not user_id or not relation_type:
            return jsonify(
                {"ok": False, "error": "user_id 和 relation_type 不能为空"}
            ), 400
        try:
            existing = await self.p.db.get_relationship(user_id)
            ok = await self.p.db.bind_relationship(
                user_id=user_id,
                relation_type=relation_type,
                relation_desc=relation_desc,
                bound_by=bound_by,
            )
            return jsonify(
                {"ok": ok, "overwrote": bool(existing), "previous": existing}
            )
        except Exception as e:
            logger.error(f"[InterstitialContext] API 添加关系失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_relationships_unbind(self):
        """POST 管理员解绑关系"""
        try:
            data = await request.get_json(silent=True) or {}
        except Exception as e:
            logger.warning(f"[InterstitialContext] API 解析 JSON 失败: {e}")
            return jsonify({"ok": False, "error": "请求体必须是合法 JSON"}), 400
        user_id = data.get("user_id", "")
        if not user_id:
            return jsonify({"ok": False, "error": "需要提供 user_id"}), 400
        try:
            ok = await self.p.db.unbind_relationship(user_id)
            return jsonify({"ok": ok})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 解绑关系失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500

    async def _api_relationship_types(self):
        """GET 获取预设关系类型（从配置 relationship_type_templates 读取）"""
        try:
            templates = self.p.config.get("relationship_type_templates", []) or []
            data = []
            for t in templates:
                # 模板中可能含 __template_key 等元字段，仅提取 type/description
                if not isinstance(t, dict):
                    continue
                data.append(
                    {
                        "type": t.get("type", ""),
                        "description": t.get("description", ""),
                    }
                )
            return jsonify({"ok": True, "data": data})
        except Exception as e:
            logger.error(f"[InterstitialContext] API 获取关系类型失败: {e}")
            return jsonify({"ok": False, "error": str(e)}), 500
