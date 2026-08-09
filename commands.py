"""指令逻辑：查看/设置/增加/减少/重置/解绑/排行

v1.5.4 模块拆分：从 main.py 迁出的指令主体。装饰器、参数解析、event.stop_event()
留在 main.py 薄壳；本类方法为 async generator（yield event.plain_result(...)），
由 main.py 薄壳 async for 转发。
"""

import astrbot.api.message_components as Comp
from astrbot.api import logger

from . import utils


class CommandService:
    def __init__(self, p, injector):
        self.p = p
        self.injector = injector

    async def view_affection(self, event):
        """查看好感度"""
        group_id = event.get_group_id() or "private"
        if not self.injector.check_rate_limit(group_id):
            yield event.plain_result("查询过于频繁，请稍后再试")
            return

        user_id = event.get_sender_id()
        session_id = utils.get_session_id(event)
        affection = await self.p.db.get_affection(user_id, session_id)
        display = utils.render_affection_display(self.p.config, affection)
        yield event.plain_result(f"你的好感度：{display}")

    async def set_affection(self, event):
        """设置好感度（管理员）"""
        message_str = event.message_str.strip()
        parts = message_str.split()
        try:
            value = int(parts[-1])
            user_id = event.get_sender_id()
            session_id = utils.get_session_id(event)
            nickname = event.get_sender_name()
            new_value = await self.p.db.set_affection(
                user_id, session_id, value, nickname
            )
            yield event.plain_result(f"好感度已设置为 {new_value}")
        except (ValueError, IndexError):
            yield event.plain_result("格式：/好感度 设置 <数值>")

    async def add_affection(self, event):
        """增加好感度（管理员）"""
        message_str = event.message_str.strip()
        parts = message_str.split()
        try:
            delta = int(parts[-1])
            user_id = event.get_sender_id()
            session_id = utils.get_session_id(event)
            nickname = event.get_sender_name()
            new_value = await self.p.db.adjust_affection(
                user_id, session_id, delta, nickname
            )
            yield event.plain_result(f"好感度 +{delta}，当前 {new_value}")
        except (ValueError, IndexError):
            yield event.plain_result("格式：/好感度 增加 <数值>")

    async def sub_affection(self, event):
        """减少好感度（管理员）"""
        message_str = event.message_str.strip()
        parts = message_str.split()
        try:
            delta = int(parts[-1])
            user_id = event.get_sender_id()
            session_id = utils.get_session_id(event)
            nickname = event.get_sender_name()
            new_value = await self.p.db.adjust_affection(
                user_id, session_id, -delta, nickname
            )
            yield event.plain_result(f"好感度 -{delta}，当前 {new_value}")
        except (ValueError, IndexError):
            yield event.plain_result("格式：/好感度 减少 <数值>")

    async def reset_affection(self, event):
        """重置好感度（管理员）"""
        initial = self.p.config.get("affection_initial", 0)
        user_id = event.get_sender_id()
        session_id = utils.get_session_id(event)
        nickname = event.get_sender_name()
        new_value = await self.p.db.set_affection(
            user_id, session_id, initial, nickname
        )
        yield event.plain_result(f"好感度已重置为 {new_value}")

    async def unbind_relationship(self, event):
        """解绑关系（本人或管理员@他人）"""
        if not self.p.config.get("enable_relationship", True):
            yield event.plain_result("关系绑定功能已禁用")
            return

        sender_id = event.get_sender_id()
        # 检查是否有 @ 提及
        message_chain = event.get_messages()
        target_user_id = None
        for comp in message_chain:
            if isinstance(comp, Comp.At):
                target_user_id = str(comp.qq)
                break

        if target_user_id:
            # 带 @，需要管理员权限
            if not event.is_admin():
                yield event.plain_result("解绑他人的关系需要管理员权限")
                return
        else:
            # 不带 @，只能解绑自己
            target_user_id = sender_id

        ok = await self.p.db.unbind_relationship(target_user_id)
        if ok:
            if target_user_id == sender_id:
                yield event.plain_result("你的关系已解除")
            else:
                yield event.plain_result(f"用户 {target_user_id} 的关系已解除")
        else:
            yield event.plain_result(f"用户 {target_user_id} 没有绑定的关系")

    async def rank_affection(self, event, count: int = 0):
        """好感度排行（群聊）"""
        group_id = event.get_group_id()
        if not group_id:
            yield event.plain_result("此指令仅在群聊中可用")
            return

        default_count = self.p.config.get("rank_default_count", 10)
        max_count = self.p.config.get("rank_max_count", 20)
        n = count if count > 0 else default_count
        n = min(n, max_count)

        ranking = await self.p.db.get_ranking(group_id, n)
        if not ranking:
            yield event.plain_result("暂无好感度数据")
            return

        # 获取头像 URL
        avatar_map = {}  # user_id -> avatar_url
        if event.get_platform_name() == "aiocqhttp":
            for entry in ranking:
                uid = entry["user_id"]
                avatar_map[uid] = f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=640"

        # 构建排行数据
        rank_data = []
        for i, entry in enumerate(ranking):
            affection = entry["affection"]
            level = utils.match_affection_rule(self.p.config, affection)
            rank_data.append(
                {
                    "rank": i + 1,
                    "user_id": entry["user_id"],
                    "nickname": entry["nickname"] or entry["user_id"],
                    "affection": affection,
                    "level": level,
                    "avatar": avatar_map.get(entry["user_id"], ""),
                }
            )

        # 获取群名
        group_name = await self.injector.get_group_name(event, group_id) or group_id

        # HTML 模板渲染排行图片
        tmpl = """<!DOCTYPE html>
<html>
<head>
  <meta charset="UTF-8">
  <style>
    * { margin: 0; padding: 0; box-sizing: border-box; }
    body { width: fit-content; background: transparent; }
  </style>
</head>
<body>
<div style="width: 700px; font-family: 'Microsoft YaHei', sans-serif; background: linear-gradient(135deg, #1a1a2e 0%, #16213e 50%, #0f3460 100%); border-radius: 20px; padding: 40px; color: #e0e0e0;">
  <div style="text-align: center; margin-bottom: 28px;">
    <h2 style="margin: 0; font-size: 30px; color: #e94560;">{{ group_name }} 好感度排行</h2>
    <p style="margin: 8px 0 0; font-size: 15px; color: #888;">TOP {{ rank_data|length }}</p>
  </div>
  {% for item in rank_data %}
  <div style="display: flex; align-items: center; padding: 14px 20px; margin-bottom: 10px; background: rgba(255,255,255,0.06); border-radius: 14px; {% if item.rank <= 3 %}border: 1px solid rgba(233,69,96,0.3);{% endif %}">
    <div style="width: 40px; text-align: center; font-size: 25px; font-weight: bold; {% if item.rank == 1 %}color: #ffd700;{% elif item.rank == 2 %}color: #c0c0c0;{% elif item.rank == 3 %}color: #cd7f32;{% else %}color: #888;{% endif %}">
      {{ item.rank }}
    </div>
    {% if item.avatar %}
    <img src="{{ item.avatar }}" style="width: 48px; height: 48px; border-radius: 50%; margin: 0 16px; object-fit: cover;" />
    {% else %}
    <div style="width: 48px; height: 48px; border-radius: 50%; margin: 0 16px; background: #333; display: flex; align-items: center; justify-content: center; font-size: 20px; color: #666;">{{ item.nickname[0] }}</div>
    {% endif %}
    <div style="flex: 1; min-width: 0;">
      <div style="font-size: 16px; font-weight: 500; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">{{ item.nickname }}</div>
      <div style="font-size: 13px; color: #888; margin-top: 3px;">ID: {{ item.user_id }}</div>
    </div>
    <div style="text-align: right; margin-left: 16px;">
      <div style="font-size: 20px; font-weight: bold; {% if item.affection >= 0 %}color: #4ecca3;{% else %}color: #e94560;{% endif %}">{{ item.affection }}</div>
      <div style="font-size: 13px; color: #aaa; margin-top: 3px;">{{ item.level }}</div>
    </div>
  </div>
  {% endfor %}
</div>
</body>
</html>"""
        # viewport_width 匹配卡片 700px，viewport_height=1 配合 full_page 按内容高度裁剪
        # 绕过 AstrBot 默认 quality=40，直接调 T2I API
        try:
            url = await utils.t2i_rank_render(
                self.p.config,
                tmpl,
                {"rank_data": rank_data, "group_name": group_name},
            )
        except Exception as e:
            logger.error(f"[InterstitialContext] 排行图片渲染失败: {e}")
            yield event.plain_result("排行图片生成失败，请稍后再试")
            return
        yield event.image_result(url)
