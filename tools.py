"""LLM 工具逻辑：mute_user / bind_relationship 主体

v1.5.4 模块拆分：从 main.py 迁出的工具主体。@filter.llm_tool 装饰器与 Args: docstring
（LLM 传参解析依赖）留在 main.py 薄壳；本类方法返回工具结果字符串。
"""

from astrbot.api import logger

from . import utils


class ToolService:
    def __init__(self, p):
        self.p = p

    async def mute_user(
        self,
        event,
        user_id: str,
        duration_minutes: int,
        reason: str = "",
    ) -> str:
        """暂时屏蔽指定用户主体逻辑"""
        if not self.p.config.get("enable_mute", True):
            return "屏蔽功能已禁用"

        session_id = utils.get_session_id(event)

        # 检查被屏蔽用户好感度：必须低于阈值（说明 bot 已对该用户态度冷淡）
        target_affection = await self.p.db.get_affection(user_id, session_id)
        threshold = self.p.config.get("mute_affection_threshold", -50)
        if target_affection > threshold:
            return (
                f"无法屏蔽：用户 {user_id} 当前好感度({target_affection})高于屏蔽阈值({threshold})，"
                f"好感度必须降至{threshold}以下才能屏蔽。"
            )

        # 参数校验
        if duration_minutes <= 0:
            return "屏蔽时长必须大于 0 分钟"
        if duration_minutes > 10080:
            return "屏蔽时长不能超过 7 天（10080 分钟）"

        sender_id = event.get_sender_id()
        _ = await self.p.db.add_mute(
            user_id=user_id,
            session_id=session_id,
            muted_by=sender_id,
            mute_reason=reason,
            duration_minutes=duration_minutes,
        )
        logger.info(
            f"[InterstitialContext] {sender_id} 屏蔽用户 {user_id}({session_id}) "
            f"{duration_minutes}分钟，原因: {reason}"
        )
        return f"已屏蔽用户 {user_id}，时长 {duration_minutes} 分钟，原因：{reason or '无'}"

    async def bind_relationship(
        self,
        event,
        user_id: str,
        relation_type: str,
        relation_desc: str = "",
    ) -> str:
        """给指定用户绑定关系主体逻辑"""
        if not self.p.config.get("enable_relationship", True):
            return "关系绑定功能已禁用"

        # 字数校验（仅校验 LLM 实际传入的内容；relation_desc 为空被预设模板回填的不参与校验）
        relation_type = (relation_type or "").strip()
        relation_desc_input = (relation_desc or "").strip()
        if not relation_type:
            return "无法绑定关系：relation_type 不能为空"

        type_hard = self.p.config.get("relationship_type_max_length_hard", 12)
        type_soft = self.p.config.get("relationship_type_max_length_soft", 6)
        desc_hard = self.p.config.get("relationship_desc_max_length_hard", 35)
        desc_soft = self.p.config.get("relationship_desc_max_length_soft", 20)

        # 硬限制：直接拒绝
        if type_hard > 0 and len(relation_type) > type_hard:
            return (
                f"无法绑定关系：relation_type 长度({len(relation_type)})超过硬上限({type_hard})，"
                f"关系类型应简短（如：师徒、朋友、亲密爱人），请勿将描述塞入类型字段"
            )
        if (
            desc_hard > 0
            and relation_desc_input
            and len(relation_desc_input) > desc_hard
        ):
            return (
                f"无法绑定关系：relation_desc 长度({len(relation_desc_input)})超过硬上限({desc_hard})，"
                f"请精简描述后重试"
            )

        # 软限制：截断 + 在返回值中告知
        truncated_notes = []
        if type_soft > 0 and len(relation_type) > type_soft:
            original_len = len(relation_type)
            relation_type = relation_type[:type_soft]
            truncated_notes.append(
                f"relation_type 已从 {original_len} 字截断至 {type_soft} 字"
            )
        if (
            desc_soft > 0
            and relation_desc_input
            and len(relation_desc_input) > desc_soft
        ):
            original_len = len(relation_desc_input)
            relation_desc_input = relation_desc_input[:desc_soft]
            truncated_notes.append(
                f"relation_desc 已从 {original_len} 字截断至 {desc_soft} 字"
            )
        # 把（可能被截断后的）输入回写，供后续 desc 回填逻辑使用
        relation_desc = relation_desc_input

        # 检查被绑定用户好感度：取该用户在当前会话的好感度，查不到记录才回退全局最高
        # （用 get_affection_or_none 区分「无记录」与「真为 0」，避免 0 好感度用户绕过门槛）
        session_id = utils.get_session_id(event)
        target_affection = await self.p.db.get_affection_or_none(user_id, session_id)
        if target_affection is None:
            try:
                user_records = await self.p.db.list_by_user(user_id)
            except Exception:
                user_records = []
            if user_records:
                target_affection = max(
                    (r.get("affection", 0) for r in user_records), default=0
                )
            else:
                target_affection = 0
        min_affection = self.p.config.get("relationship_min_affection", 30)
        if target_affection < min_affection:
            return f"无法绑定关系：用户 {user_id} 当前好感度({target_affection})未达到绑定要求({min_affection})"

        # 检查是否已有关系（一对一约束）
        existing = await self.p.db.get_relationship(user_id)
        if existing:
            return f"用户 {user_id} 已有关系 [{existing['relation_type']}]，如需更换请先解绑"

        # 未提供描述时，优先匹配预设模板，最后回退默认描述
        if not relation_desc:
            templates = self.p.config.get("relationship_type_templates", []) or []
            for t in templates:
                if isinstance(t, dict) and t.get("type") == relation_type:
                    relation_desc = t.get("description", "")
                    break
        if not relation_desc:
            relation_desc = (
                f"你是用户的{relation_type}，请以{relation_type}的身份与对方交流。"
            )

        bound_by = event.get_sender_id()
        ok = await self.p.db.bind_relationship(
            user_id=user_id,
            relation_type=relation_type,
            relation_desc=relation_desc,
            bound_by=bound_by,
        )
        if ok:
            msg = f"已为用户 {user_id} 绑定关系：[{relation_type}]"
            if truncated_notes:
                msg += "；注意：" + "；".join(truncated_notes)
            return msg
        return "绑定关系失败，请稍后重试"
