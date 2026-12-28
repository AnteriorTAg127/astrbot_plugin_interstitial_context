from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, register
from astrbot.core.message.components import Plain

from . import utils
from .commands import CommandService
from .db import AffectionDB
from .injector import Injector
from .tools import ToolService
from .utils import PLUGIN_NAME, get_session_id
from .webapi import WebApiService

# Config switch -> LLM tool name owned by this plugin.
LLM_TOOL_SWITCHES = (
    ("mute_user", "enable_mute"),
    ("bind_relationship", "enable_relationship"),
)


@register(PLUGIN_NAME, "AnteriorTAg127", "轻量上下文注入插件", "1.5.6")
class InterstitialContextPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        # 数据库
        self.db = AffectionDB()
        # 服务层（v1.5.4 模块拆分：装饰方法留本文件，逻辑委托各 service）
        self.injector = Injector(self)
        self.commands = CommandService(self, self.injector)
        self.tools = ToolService(self)
        self.webapi = WebApiService(self)
        self.webapi.register()

    @filter.on_plugin_loaded()
    async def sync_llm_tool_switches(self, metadata):
        """Sync config switches to persistent LLM tool state after tool registration.

        AstrBot v4.30.5 snapshots global_resource_settings at the beginning of
        load() and re-applies it at the end. Reconciling here, after tools are
        registered and bound, ensures both off -> on and on -> off are persisted
        before the next load/reload, including the same-process reload path.
        It also migrates legacy plugin KV data into SQLite on startup.
        """
        if metadata.module_path != self.__class__.__module__:
            return
        await self._migrate_legacy_kv()
        await self._sync_llm_tool_switches()

    async def _migrate_legacy_kv(self):
        """Initialize SQLite and import legacy plugin KV data once on startup."""
        try:
            await self.db.init_db()
            await self.db.migrate_from_kv(self.get_kv_data, self.delete_kv_data)
        except Exception as e:
            logger.warning(
                f"[InterstitialContext] legacy KV migration failed: {e}",
                exc_info=True,
            )

    async def _sync_llm_tool_switches(self):
        """Apply each config switch to its registered LLM tool."""
        for tool_name, config_key in LLM_TOOL_SWITCHES:
            enabled = bool(self.config.get(config_key, True))
            try:
                if enabled:
                    ok = await self.context.activate_llm_tool_async(tool_name)
                    action = "enabled"
                else:
                    ok = await self.context.deactivate_llm_tool_async(tool_name)
                    action = "disabled"
                if ok:
                    logger.info(
                        f"[InterstitialContext] {config_key}={str(enabled).lower()}: "
                        f"{action} {tool_name} tool"
                    )
                else:
                    logger.warning(
                        f"[InterstitialContext] {config_key}={str(enabled).lower()}: "
                        f"{tool_name} tool not found"
                    )
            except Exception as e:
                logger.warning(
                    f"[InterstitialContext] failed to sync {tool_name} tool state: {e}"
                )

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, req: ProviderRequest):
        """LLM 请求前注入上下文"""
        await self.injector.process(event, req)

    @filter.on_llm_response()
    async def on_llm_response(self, event: AstrMessageEvent, response: LLMResponse):
        """LLM 回复后解析好感度变化"""
        plain_comps = (
            [comp for comp in response.result_chain.chain if isinstance(comp, Plain)]
            if response.result_chain is not None
            else []
        )
        resp_text = (
            " ".join(comp.text for comp in plain_comps)
            if plain_comps
            else (response.completion_text or "")
        )
        matches = utils.AFFECTION_TAG_RE.findall(resp_text)

        if matches:
            try:
                max_change = self.config.get("max_affection_change", 5)
                deltas = []
                for m in matches:
                    d = int(m)
                    if max_change > 0:
                        d = max(-max_change, min(max_change, d))
                    deltas.append(d)
                total_delta = sum(deltas)
                if max_change > 0:
                    total_delta = max(-max_change, min(max_change, total_delta))
                min_val = self.config.get("affection_min", -100)
                max_val = self.config.get("affection_max", 100)
                user_id = event.get_sender_id()
                session_id = get_session_id(event)
                nickname = event.get_sender_name()
                current = await self.db.get_affection(user_id, session_id)
                new_affection = max(min_val, min(max_val, current + total_delta))
                await self.db.set_affection(
                    user_id, session_id, new_affection, nickname
                )
                logger.debug(f"好感度变化: {total_delta:+d}, 新值: {new_affection}")
            except Exception as e:
                logger.error(
                    f"[InterstitialContext] 好感度解析失败，跳过更新: {e}",
                    exc_info=True,
                )
            finally:
                # 无论好感度更新成功与否，都从回复中剥离协议标签（标签对用户不可见）
                cleaned = utils.AFFECTION_TAG_RE.sub("", resp_text).strip()
                if cleaned != resp_text:
                    if plain_comps:
                        for comp in plain_comps:
                            comp.text = utils.AFFECTION_TAG_RE.sub(
                                "", comp.text
                            ).strip()
                    else:
                        response.completion_text = cleaned

    # ==================== 管理指令 ====================

    @filter.command_group("好感度")
    def affection_cmd(self):
        """好感度管理指令组"""

    @affection_cmd.command("查看")
    async def view_affection(self, event: AstrMessageEvent):
        """查看好感度"""
        event.stop_event()
        async for res in self.commands.view_affection(event):
            yield res

    @affection_cmd.command("设置")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def set_affection(self, event: AstrMessageEvent):
        """设置好感度（管理员）"""
        event.stop_event()
        async for res in self.commands.set_affection(event):
            yield res

    @affection_cmd.command("增加")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def add_affection(self, event: AstrMessageEvent):
        """增加好感度（管理员）"""
        event.stop_event()
        async for res in self.commands.add_affection(event):
            yield res

    @affection_cmd.command("减少")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def sub_affection(self, event: AstrMessageEvent):
        """减少好感度（管理员）"""
        event.stop_event()
        async for res in self.commands.sub_affection(event):
            yield res

    @affection_cmd.command("重置")
    @filter.permission_type(filter.PermissionType.ADMIN)
    async def reset_affection(self, event: AstrMessageEvent):
        """重置好感度（管理员）"""
        event.stop_event()
        async for res in self.commands.reset_affection(event):
            yield res

    @affection_cmd.command("解绑关系")
    async def unbind_relationship_cmd(self, event: AstrMessageEvent):
        """解绑关系（本人或管理员@他人）"""
        event.stop_event()
        async for res in self.commands.unbind_relationship(event):
            yield res

    @affection_cmd.command("排行")
    @filter.event_message_type(filter.EventMessageType.GROUP_MESSAGE)
    async def rank_affection(self, event: AstrMessageEvent, count: int = 0):
        """好感度排行（群聊）"""
        event.stop_event()
        async for res in self.commands.rank_affection(event, count):
            yield res

    # ==================== LLM 工具 ====================

    @filter.llm_tool(name="mute_user")
    async def mute_user_tool(
        self,
        event: AstrMessageEvent,
        user_id: str,
        duration_minutes: int,
        reason: str = "",
    ):
        """暂时屏蔽指定用户，在指定时间内该用户不会收到 bot 的回复。在哪个群聊调用就在哪个群屏蔽，私聊调用则在私聊屏蔽。

        Args:
            user_id(string): 被屏蔽用户的 ID
            duration_minutes(int): 屏蔽时长，单位分钟（最大 10080 = 7 天）
            reason(string): 屏蔽原因（可选）
        """
        return await self.tools.mute_user(event, user_id, duration_minutes, reason)

    @filter.llm_tool(name="bind_relationship")
    async def bind_relationship_tool(
        self,
        event: AstrMessageEvent,
        user_id: str,
        relation_type: str,
        relation_desc: str = "",
    ):
        """给指定用户绑定关系，绑定后该用户与 bot 的对话会体现关系设定。全局唯一，一个用户只能绑定一个关系。

        Args:
            user_id(string): 被绑定用户的 ID（全局唯一）
            relation_type(string): 关系类型名称（简短，如：师徒、主从、搭档、朋友、爱人），建议不超过 6 字，超过 12 字会被拒绝
            relation_desc(string): 关系描述文本（可选，不填则使用预设模板或默认描述），建议不超过 20 字，超过 35 字会被拒绝
        """
        return await self.tools.bind_relationship(
            event, user_id, relation_type, relation_desc
        )

    # ==================== terminate ====================

    async def terminate(self):
        """插件卸载时调用"""
        await self.db.close()
