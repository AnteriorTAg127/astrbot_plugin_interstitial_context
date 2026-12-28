"""注入引擎：快照状态机 + 注入文本构建 + 衰减/静默检查 + 群名

v1.5.4 模块拆分：从 main.py 迁出的 on_llm_request 主体与注入相关内存状态。
状态归属：本类独占 _inject_snapshot/_freeze_state/_rate_limit/_last_relation_speaker/_last_static_info，
commands 通过 check_rate_limit/get_group_name 访问共享能力。
"""

import asyncio
from datetime import datetime

from astrbot.api import logger
from astrbot.core.agent.message import TextPart

from . import utils


class Injector:
    def __init__(self, p):
        self.p = p
        # 内存缓存
        self._inject_snapshot = {}  # {cache_key: {affection_range_key, time_segment, user_id}}
        self._freeze_state = {}  # {cache_key: freeze_start_datetime}
        self._rate_limit = {}  # {group_id: {count, window_start}}
        # 群聊维度：上一位「关系绑定」发话人，用于下一位非该用户发话时一次性注入去歧义提示
        # {group_id: {"user_id","nickname","relation_type","relation_desc"}}
        self._last_relation_speaker = {}
        self._last_static_info = {}  # {cache_key: 上一轮 static_info}，用于日志"system_prompt 是否变动"判定
        self._history_len = {}  # {cache_key: (上一次 len(req.contexts), 记录时间)}，压缩检测的门①
        self._group_name_cache = {}  # {group_id: (群名, 获取时间)}，群名 TTL 缓存
        self._last_cache_cleanup = datetime.now()  # 上次缓存清理时间
        # Serialize decay + last_active refresh per (user_id, session_id) so
        # concurrent LLM requests cannot double-apply decay.
        self._decay_locks: dict[tuple[str, str], asyncio.Lock] = {}

    def _strip_user_affection_tags(self, req):
        """从当前用户消息（req.prompt）与历史消息（req.contexts）中剥离 <affection> 标签。

        只处理 role=user 与 role=assistant 的文本；注入文本
        （extra_user_content_parts）与 system_prompt 不含该标签，不受影响。
        历史 assistant 消息中残留的标签会诱导 LLM 复读并让 on_llm_response 刷分，
        因此一并剥离；剥离只改本次请求的文本内容，不影响持久化历史。
        """
        if getattr(req, "prompt", None):
            req.prompt = utils.strip_affection_tags(req.prompt)
        contexts = req.contexts if isinstance(req.contexts, list) else []
        for ctx in contexts:
            if not isinstance(ctx, dict) or ctx.get("role") not in (
                "user",
                "assistant",
            ):
                continue
            content = ctx.get("content")
            cleaned, changed = utils.strip_affection_tags_from_content(content)
            if changed:
                ctx["content"] = cleaned

    def check_rate_limit(self, group_id: str) -> bool:
        """查看指令速率限制（/好感度 查看 使用）"""
        return utils.check_rate_limit(self.p.config, group_id, self._rate_limit)

    async def get_group_name(self, event, group_id: str) -> str | None:
        """通过协议端 API 获取群名称，失败返回 None（30 分钟 TTL 缓存，避免每轮都打网络）"""
        cached = self._group_name_cache.get(group_id)
        if cached:
            name, ts = cached
            if (datetime.now() - ts).total_seconds() < 1800:
                return name
        try:
            if event.get_platform_name() == "aiocqhttp":
                from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
                    AiocqhttpMessageEvent,
                )

                assert isinstance(event, AiocqhttpMessageEvent)
                ret = await event.bot.api.call_action(
                    "get_group_info", group_id=int(group_id)
                )
                name = ret.get("group_name", "")
                if name:
                    self._group_name_cache[group_id] = (name, datetime.now())
                return name
        except Exception as e:
            logger.debug(f"[InterstitialContext] 获取群名失败: {e}")
        return None

    def _cleanup_caches(self):
        """定期清理内存缓存，移除过期条目"""
        now = datetime.now()
        # 每小时最多清理一次
        if (now - self._last_cache_cleanup).total_seconds() < 3600:
            return
        self._last_cache_cleanup = now

        # 清理过期的速率限制窗口
        window = self.p.config.get("view_rate_limit_window", 5)
        expired_groups = [
            g
            for g, info in self._rate_limit.items()
            if (now - info["window_start"]).total_seconds() / 60 > window
        ]
        for g in expired_groups:
            del self._rate_limit[g]

        # 清理过期的压缩检测历史长度记录（>24h）
        expired_history = [
            k
            for k, (_, ts) in self._history_len.items()
            if (now - ts).total_seconds() > 86400
        ]
        for k in expired_history:
            del self._history_len[k]

        # 清理过期的群名缓存（>30min）
        expired_group_names = [
            g
            for g, (_, ts) in self._group_name_cache.items()
            if (now - ts).total_seconds() > 1800
        ]
        for g in expired_group_names:
            del self._group_name_cache[g]

        # 清理冻结状态中已完全恢复的条目（防御性检查）
        freeze_duration = self.p.config.get("freeze_duration", 24.0)
        recovery_rate = self.p.config.get("recovery_rate", 5.0)
        recovered_keys = []
        for key, freeze_start in self._freeze_state.items():
            elapsed = (now - freeze_start).total_seconds() / 3600
            if elapsed > freeze_duration:
                recovery_hours = elapsed - freeze_duration
                recovered_prob = (recovery_rate / 100.0) * recovery_hours
                if recovered_prob >= 1.0:
                    recovered_keys.append(key)
        for key in recovered_keys:
            del self._freeze_state[key]

    async def _calculate_decay(self, user_id: str, session_id: str) -> int:
        """计算好感度衰减，返回衰减后的好感度"""
        config = self.p.config
        if not config.get("enable_decay", True):
            return await self.p.db.get_affection(user_id, session_id)

        last_active_str = await self.p.db.get_last_active(user_id, session_id)

        if not last_active_str:
            return await self.p.db.get_affection(user_id, session_id)

        try:
            last_active = datetime.fromisoformat(last_active_str)
        except (ValueError, TypeError):
            return await self.p.db.get_affection(user_id, session_id)
        # 统一为 naive，避免历史/迁移数据含时区导致减法抛 TypeError
        if last_active.tzinfo is not None:
            last_active = last_active.replace(tzinfo=None)

        now = datetime.now()
        elapsed_hours = (now - last_active).total_seconds() / 3600
        decay_timeout = config.get("decay_timeout", 48.0)

        if elapsed_hours <= decay_timeout:
            return await self.p.db.get_affection(user_id, session_id)

        # 超时，计算衰减
        decay_rate = config.get("decay_rate", 1.0)
        decay_floor = config.get("decay_floor", -100)
        overtime = elapsed_hours - decay_timeout
        decay_amount = overtime * decay_rate

        current = await self.p.db.get_affection(user_id, session_id)
        new_value = max(current - decay_amount, decay_floor)
        # clamp
        min_val = config.get("affection_min", -100)
        max_val = config.get("affection_max", 100)
        new_value = max(min_val, min(max_val, int(new_value)))
        await self.p.db.set_affection_and_last_active(
            user_id, session_id, new_value, datetime.now().isoformat()
        )

        logger.debug(f"好感度衰减: {current} -> {new_value} (超时{overtime:.1f}小时)")
        return new_value

    async def _update_last_active(self, user_id: str, session_id: str):
        """更新最后活跃时间"""
        affection_initial = self.p.config.get("affection_initial", 0)
        await self.p.db.update_last_active(
            user_id, session_id, datetime.now().isoformat(), affection_initial
        )

    async def _apply_decay_and_activity(self, user_id: str, session_id: str) -> int:
        """Serialize decay computation and last_active refresh for one user/session.

        Args:
            user_id: Sender identifier.
            session_id: Conversation scope identifier.

        Returns:
            Affection value after decay.
        """
        key = (user_id, session_id)
        lock = self._decay_locks.get(key)
        if lock is None:
            lock = self._decay_locks.setdefault(key, asyncio.Lock())
        async with lock:
            affection = await self._calculate_decay(user_id, session_id)
            # 2. 更新最后活跃时间（无论是否回复都更新，避免衰减持续累积）
            await self._update_last_active(user_id, session_id)
            return affection

    async def process(self, event, req):
        """LLM 请求前注入上下文"""
        self._cleanup_caches()
        cache_key = utils.get_cache_key(event)
        user_id = event.get_sender_id()
        nickname = event.get_sender_name()
        group_id = event.get_group_id()
        session_id = utils.get_session_id(event)
        no_save = self.p.config.get("inject_no_save", True)

        # 0. 屏蔽检查（最早执行，跳过所有后续处理）
        if self.p.config.get("enable_mute", True):
            mute_info = await self.p.db.check_muted(user_id, session_id)
            if mute_info:
                logger.info(
                    f"[InterstitialContext] {cache_key} 被屏蔽，原因: {mute_info.get('mute_reason', '')}"
                )
                event.stop_event()
                return

        # 0.5 剥离用户消息（含历史）中的好感度协议标签：
        # 协议规定 <affection>±N</affection> 只能由 LLM 在回复中输出，用户在消息里伪造会
        # 诱导 LLM 复读标签、并让 on_llm_response 误判好感度（刷分）。任意位置一律剥离。
        prompt_had_text = bool(getattr(req, "prompt", None))
        self._strip_user_affection_tags(req)
        if (
            prompt_had_text
            and not getattr(req, "prompt", None)
            and not getattr(req, "image_urls", None)
            and not getattr(req, "audio_urls", None)
            and not getattr(req, "extra_user_content_parts", None)
        ):
            # 消息仅含协议标签（剥离后无实质内容），终止请求、不回复
            logger.info(
                f"[InterstitialContext] {cache_key} 消息仅含 <affection> 协议标签，已剥离并忽略"
            )
            event.stop_event()
            return

        # 更新昵称
        if nickname:
            affection_initial = self.p.config.get("affection_initial", 0)
            await self.p.db.upsert_nickname(
                user_id, session_id, nickname, affection_initial
            )

        # 1 & 2. Decay and last_active refresh as one serialized step
        affection = await self._apply_decay_and_activity(user_id, session_id)

        # 3. 回复概率判定（低于激活阈值时按概率不回复；语气冷淡感由等级模板表达）
        activation_threshold = self.p.config.get("activation_threshold", 0)
        if affection < activation_threshold:
            should_reply = utils.check_reply_probability(
                self.p.config, affection, cache_key, self._freeze_state
            )
            if not should_reply:
                logger.info(
                    f"[InterstitialContext] {cache_key} 好感度 {affection} 低于激活阈值 {activation_threshold}，回复概率判定不回复"
                )
                event.stop_event()
                return

        # 3.5 压缩检测（save 模式）：len-drop 仅作门①，命中后再扫最后 N 条中本用户注入标记（门②）
        # no_save=true 时注入为临时内容、不持久化，标记永不进历史，不检测（每轮注入自愈）。
        contexts = req.contexts if isinstance(req.contexts, list) else []
        snapshot = self._inject_snapshot.get(cache_key, {})
        history_len = len(contexts)
        prev_len_info = self._history_len.get(cache_key)
        prev_len = prev_len_info[0] if prev_len_info else None
        self._history_len[cache_key] = (history_len, datetime.now())
        len_dropped = prev_len is not None and history_len < prev_len
        compressed_away = (
            (not no_save)
            and self.p.config.get("reinject_on_compress", True)
            and bool(snapshot)
            and len_dropped
            and not utils.injection_marker_in_recent(contexts, user_id)
        )
        if compressed_away:
            logger.info(
                f"[InterstitialContext] {cache_key} 检测到上下文压缩（历史 {prev_len}→{history_len}，"
                f"本用户注入标记已消失），强制完整重注入"
            )

        system_sections = []  # system_prompt 注入项（日志用）

        # 4. 静态信息注入 system_prompt
        if group_id:
            group_name = await self.get_group_name(event, group_id)
            if group_name:
                static_info = f"[当前对话:群聊{group_name}({group_id})]"
                await self.p.db.upsert_session_name(group_id, group_name)
            else:
                static_info = f"[当前对话:群聊{group_id}]"
        else:
            static_info = f"[当前对话:私聊 用户{nickname}({user_id})]"
        system_sections.append(("当前对话", static_info))

        # 4a. 好感度变化提示
        hint = self.p.config.get("affection_change_hint", "")
        if hint:
            max_change = self.p.config.get("max_affection_change", 5)
            hint_text = utils.safe_format(hint, max_change=max_change)
            static_info += "\n" + hint_text
            system_sections.append(("affection_change_hint", hint_text))

        # 4a-2. 上下文标签元指令（system_prompt，一次注入享受 prompt caching）
        meta_hint = self.p.config.get("context_meta_hint", "")
        if meta_hint:
            static_info += "\n" + meta_hint
            system_sections.append(("context_meta_hint", meta_hint))

        # 4b. 好感度等级语言模板（如「刚刚认识，有点害羞」）随用户消息注入（见 step 5）。
        # 它会随好感度等级变化，因此私聊/群聊统一走 user prompt，不放进 system_prompt。
        # 此处仅做等级变更判定，实际拼接在 step 5。
        affection_range_key_for_hint = utils.get_affection_range_key(
            self.p.config, affection
        )
        snapshot_for_hint = self._inject_snapshot.get(cache_key, {})
        level_changed = (
            snapshot_for_hint.get("affection_range_key") != affection_range_key_for_hint
            or snapshot_for_hint.get("user_id") != user_id
        )
        inject_level_hint = self.p.config.get(
            "enable_affection_change_hint", True
        ) and (level_changed or no_save or compressed_away)

        # 4c. 关系描述注入（独立开关控制）
        # 私聊用 relationship_inject_template_private 注入到 system prompt
        # 群聊则在 step 5 跟随 inject_template 注入用户消息
        rel = None
        if self.p.config.get("enable_relationship", True):
            rel = await self.p.db.get_relationship(user_id)
            if rel and not group_id:
                priv_tpl = self.p.config.get(
                    "relationship_inject_template_private",
                    "[关系设定] 你与对方的关系为「{relation_type}」。{relation_desc}",
                )
                if priv_tpl:
                    rel_text = utils.format_relationship(
                        priv_tpl, user_id, nickname, rel
                    )
                    if rel_text:
                        static_info += "\n" + rel_text
                        system_sections.append(("私聊关系", rel_text))
        # system_prompt 是否较上一轮变动（日志标注用）
        sys_changed = static_info != self._last_static_info.get(cache_key)
        self._last_static_info[cache_key] = static_info
        if self.p.config.get("inject_system_prompt_position", "before") == "before":
            req.system_prompt = static_info + "\n" + req.system_prompt
        else:
            req.system_prompt += "\n" + static_info

        # 5. 动态信息注入用户消息（好感度、时间区间、群聊关系）
        # 压缩检测见 step 3.5，此处沿用其计算结果。
        affection_range_key = utils.get_affection_range_key(self.p.config, affection)
        time_segment_key, time_segment_text, time_period = utils.get_time_segment(
            self.p.config
        )
        # 群聊关系类型也纳入变更检测：关系变化时强制重新注入
        relation_key = rel.get("relation_type", "") if (rel and group_id) else ""

        changed = (
            snapshot.get("affection_range_key") != affection_range_key
            or snapshot.get("time_segment") != time_segment_key
            or snapshot.get("user_id") != user_id
            or snapshot.get("relation_key") != relation_key
        )

        # 双档决策：满足以下任一 → 完整档；否则精简档（若开启）
        # - 首次发话（无 snapshot）
        # - 任一维度变化（changed）
        # - no_save 模式且未开启精简档兼容（保持旧行为下每轮完整注入）
        # - 精简档功能关闭 / 周期设为 0
        # - full_round_counter 达到兜底周期
        enable_compact = self.p.config.get("enable_compact_inject", True)
        full_interval = self.p.config.get("full_inject_interval", 10)
        prev_counter = snapshot.get("full_round_counter", 0) if snapshot else 0
        use_full = (
            not snapshot
            or changed
            or compressed_away
            or not enable_compact
            or full_interval <= 0
            or prev_counter + 1 >= full_interval
        )
        # 注入原因（日志标注用），与 use_full 同步
        if not snapshot:
            inject_reason = "首次"
        elif changed:
            inject_reason = "变化"
        elif compressed_away:
            inject_reason = "压缩恢复"
        elif not enable_compact or full_interval <= 0:
            inject_reason = "精简关闭"
        elif prev_counter + 1 >= full_interval:
            inject_reason = "兜底"
        else:
            inject_reason = "增量"

        if (
            changed
            or not snapshot
            or no_save
            or compressed_away
            or not enable_compact
            or full_interval <= 0
        ):
            affection_display = utils.match_affection_rule(self.p.config, affection)
            if use_full:
                inject_template = self.p.config.get(
                    "inject_template",
                    "<{nickname}好感{affection_display}> <{time_segment}>",
                )
                try:
                    inject_text = inject_template.format(
                        user_id=user_id,
                        nickname=nickname,
                        affection_display=affection_display,
                        time_segment=time_segment_text,
                    )
                except (KeyError, IndexError) as e:
                    logger.warning(
                        f"[InterstitialContext] inject_template 格式化失败: {e}，使用原文本"
                    )
                    inject_text = inject_template
                inject_mode = "full"
                next_counter = 0
            else:
                compact_template = self.p.config.get(
                    "inject_template_compact",
                    "<id={user_id}|{nickname}|{affection_display}|{relation_short}|{time_period}>",
                )
                relation_short = (
                    rel.get("relation_type", "") if (rel and group_id) else ""
                )
                # 私聊也允许精简模板体现关系（若有）
                if not group_id and rel:
                    relation_short = rel.get("relation_type", "")
                try:
                    inject_text = compact_template.format(
                        user_id=user_id,
                        nickname=nickname,
                        affection_display=affection_display,
                        relation_short=relation_short,
                        time_period=time_period,
                    )
                except (KeyError, IndexError) as e:
                    logger.warning(
                        f"[InterstitialContext] inject_template_compact 格式化失败: {e}，使用原文本"
                    )
                    inject_text = compact_template
                inject_mode = "compact"
                next_counter = prev_counter + 1

            # 好感度等级语言模板：仅完整档拼接（等级变化时才有意义）
            if use_full and inject_level_hint:
                rule_hint = utils.get_level_change_hint(self.p.config, affection)
                if rule_hint:
                    inject_text = inject_text + " " + rule_hint

            # 群聊关系：仅完整档拼接（精简模板已含 relation_short）
            if use_full and rel and group_id:
                group_tpl = self.p.config.get(
                    "relationship_inject_template_group",
                    "<{nickname}与你的关系:{relation_type}>",
                )
                if group_tpl:
                    rel_text = utils.format_relationship(
                        group_tpl, user_id, nickname, rel
                    )
                    if rel_text:
                        inject_text = inject_text + " " + rel_text

            # 关系切换去歧义：群聊里上一关系发话人 ≠ 当前发话人 → 注入一次提示，注入后立即清除
            # 该状态在 step 5 末尾（当前发话人本身是关系对象时）刷新
            if (
                group_id
                and self.p.config.get("enable_relationship", True)
                and self._last_relation_speaker.get(group_id)
                and self._last_relation_speaker[group_id].get("user_id") != user_id
            ):
                prev = self._last_relation_speaker[group_id]
                disambig_tpl = self.p.config.get(
                    "relationship_disambiguation_template", ""
                )
                if disambig_tpl:
                    try:
                        disambig_text = disambig_tpl.format(
                            user_id=user_id,
                            nickname=nickname,
                            prev_user_id=prev.get("user_id", ""),
                            prev_nickname=prev.get("nickname", ""),
                            prev_relation_type=prev.get("relation_type", ""),
                            prev_relation_desc=prev.get("relation_desc", ""),
                        )
                    except (KeyError, IndexError) as e:
                        logger.warning(
                            f"[InterstitialContext] 关系去歧义模板格式化失败: {e}，使用原文本"
                        )
                        disambig_text = ""
                    if disambig_text:
                        inject_text = inject_text + " " + disambig_text
                # 无论模板是否有效都清除，保证"只注入一次"
                self._last_relation_speaker.pop(group_id, None)
                # 同时清空关系对象的注入快照与历史长度记录：LLM 上下文里刚出现"不是主人"的歧义提示，
                # 关系对象下次发话必须重新完整注入身份/关系，避免 LLM 延续歧义语境。
                prev_user_id = prev.get("user_id")
                if prev_user_id:
                    prev_key = f"{group_id}:{prev_user_id}"
                    self._inject_snapshot.pop(prev_key, None)
                    self._history_len.pop(prev_key, None)

            # 追加插件自注入标记：随注入文本一并持久化，供压缩检测（step 3.5 门②）判断注入是否仍在历史中
            inject_text = inject_text + " " + utils.build_injection_marker(user_id)

            part = TextPart(text=inject_text)
            if no_save:
                part.mark_as_temp()
            req.extra_user_content_parts.append(part)

            # 更新快照
            self._inject_snapshot[cache_key] = {
                "affection_range_key": affection_range_key,
                "time_segment": time_segment_key,
                "user_id": user_id,
                "relation_key": relation_key,
                "full_round_counter": next_counter,
            }
        else:
            logger.debug(f"[InterstitialContext] {cache_key} 无变更，跳过注入")
            inject_mode = None
            inject_reason = "跳过"
            inject_text = None

        # 刷新"上一位关系发话人"（仅群聊、当前发话人本身是关系对象时）
        # 注意：此处放在 changed 分支外——A 多次连发时也持续刷新，避免昵称/描述滞后
        if group_id and rel and self.p.config.get("enable_relationship", True):
            self._last_relation_speaker[group_id] = {
                "user_id": user_id,
                "nickname": nickname,
                "relation_type": rel.get("relation_type", ""),
                "relation_desc": rel.get("relation_desc", ""),
            }

        # 汇总打印本轮注入内容（system / user 分行，便于排查）
        sys_parts = []
        for _name, _text in system_sections:
            if len(_text) > 40:
                sys_parts.append(f"{_name}({len(_text)}字)")
            else:
                sys_parts.append(_text)
        sys_str = " | ".join(sys_parts) if sys_parts else "（无）"
        sys_tag = "已变动" if sys_changed else "未变动"
        logger.info(f"[InterstitialContext] {cache_key}")
        logger.info(f"  ↳ system_prompt({sys_tag}): {sys_str}")
        if inject_mode:
            logger.info(
                f"  ↳ user 消息({len(inject_text)}字, mode={inject_mode}/{inject_reason}): {inject_text}"
            )
        else:
            logger.info("  ↳ user 消息: 跳过（无变更）")
