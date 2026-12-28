"""纯函数工具集：时间分区/等级匹配/等级语言变化/关系格式化/回复概率/冻结恢复/t2i 渲染/速率限制

v1.5.4 模块拆分：从 main.py 迁出的无状态函数，插件状态经参数显式传入，不持有插件引用。
"""

import random
import re
import ssl
from datetime import datetime

import aiohttp
import certifi

from astrbot.api import logger

# 插件名单一来源（main.py / webapi.py 均从此引用，改名只需改一处）
PLUGIN_NAME = "astrbot_plugin_interstitial_context"

# 好感度协议标签正则：容忍标签内空白、大小写变体（严格格式 <affection>±N</affection>）
AFFECTION_TAG_RE = re.compile(r"<affection>\s*([+-]?\d+)\s*</affection>", re.IGNORECASE)


def strip_affection_tags(text: str) -> str:
    """从文本中剥离好感度协议标签。

    协议规定 <affection>±N</affection> 只能由 LLM 在回复中输出：on_llm_response 解析后即被移除。
    用户在消息里伪造该标签会诱导 LLM 复读标签、并让好感度被手动刷分，因此对用户消息（含历史）
    中的任意位置标签（包括"标签后还有文字"）一律剥离。
    """
    if not text:
        return text
    return AFFECTION_TAG_RE.sub("", text).strip()


def strip_affection_tags_from_content(content) -> tuple[object, bool]:
    """Strip <affection> tags from a chat message's content (string or OpenAI parts).

    Returns:
        (content, changed): the possibly new content object and whether any tag
        was removed. Input is left untouched when no tag is present.
    """
    if isinstance(content, str):
        cleaned = strip_affection_tags(content)
        return cleaned, cleaned != content

    if not isinstance(content, list):
        return content, False

    changed = False
    new_content = []
    for item in content:
        if (
            isinstance(item, dict)
            and item.get("type") == "text"
            and isinstance(item.get("text"), str)
        ):
            cleaned = strip_affection_tags(item["text"])
            if cleaned != item["text"]:
                item = {**item, "text": cleaned}
                changed = True
        new_content.append(item)
    return (new_content if changed else content), changed


def safe_format(template: str, **kwargs) -> str:
    """安全格式化模板，失败时回退原文本并告警（不中断调用方）"""
    try:
        return template.format(**kwargs)
    except (KeyError, IndexError, ValueError) as e:
        logger.warning(f"[InterstitialContext] 模板格式化失败: {e}，使用原文本")
        return template


def build_injection_marker(user_id: str) -> str:
    """构建注入标记：由插件自注入、与用户模板无关，用于压缩后判断注入是否仍在历史中"""
    return f"<ic:{user_id}>"


def injection_marker_in_recent(
    contexts: list, user_id: str, last_messages: int = 20
) -> bool:
    """检查最后 last_messages 条历史消息中是否存在本用户的注入标记"""
    pattern = re.compile(r"<ic:" + re.escape(user_id) + r">")
    for msg in contexts[-last_messages:]:
        content = msg.get("content", "") if isinstance(msg, dict) else ""
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = " ".join(
                str(b.get("text", ""))
                for b in content
                if isinstance(b, dict) and b.get("text")
            )
        else:
            text = ""
        if pattern.search(text):
            return True
    return False


def get_session_id(event) -> str:
    """获取会话ID，群聊用群ID，私聊用 private:user_id"""
    group_id = event.get_group_id()
    if group_id:
        return group_id
    return f"private:{event.get_sender_id()}"


def get_cache_key(event) -> str:
    """获取缓存key，群聊用群ID+用户ID，私聊用用户ID（仅用于内存缓存）"""
    group_id = event.get_group_id()
    user_id = event.get_sender_id()
    if group_id:
        return f"{group_id}:{user_id}"
    return f"private:{user_id}"


def format_relationship(template: str, user_id: str, nickname: str, rel: dict) -> str:
    """格式化关系注入模板，格式化失败时回退原文本"""
    if not template:
        return ""
    try:
        return template.format(
            user_id=user_id,
            nickname=nickname or "",
            relation_type=rel.get("relation_type", ""),
            relation_desc=rel.get("relation_desc", ""),
        )
    except (KeyError, IndexError) as e:
        logger.warning(f"[InterstitialContext] 关系模板格式化失败: {e}，使用原文本")
        return template


def match_affection_rule(config, affection: int) -> str:
    """根据好感度匹配范围段，返回显示文字"""
    rules = config.get("affection_rules", [])
    for rule in rules:
        range_min = rule.get("range_min", -100)
        range_max = rule.get("range_max", 100)
        display_text = rule.get("display_text", "")
        if range_min <= affection <= range_max:
            return display_text
    return str(affection)


def get_level_change_hint(config, affection: int) -> str:
    """获取当前好感度等级的语言变化模板"""
    rules = config.get("affection_rules", [])
    for rule in rules:
        range_min = rule.get("range_min", -100)
        range_max = rule.get("range_max", 100)
        if range_min <= affection <= range_max:
            template = rule.get("change_hint_template", "")
            if template:
                display_text = rule.get("display_text", "")
                try:
                    return template.format(
                        affection=affection,
                        display_text=display_text,
                    )
                except (KeyError, IndexError) as e:
                    logger.warning(
                        f"[InterstitialContext] 等级语言模板格式化失败: {e}，使用原文本"
                    )
                    return template
            break
    return ""


def get_affection_range_key(config, affection: int) -> str:
    """获取好感范围段的唯一标识（用于变更判定）"""
    rules = config.get("affection_rules", [])
    for rule in rules:
        if rule.get("range_min", -100) <= affection <= rule.get("range_max", 100):
            return f"{rule.get('range_min')}-{rule.get('range_max')}"
    return f"unmatched:{affection}"


def render_affection_display(config, affection: int) -> str:
    """渲染好感度显示文本（仅 /好感度 查看 与排行榜，不影响注入）"""
    mode = config.get("affection_display_mode", "text")
    label = match_affection_rule(config, affection)
    if mode == "number":
        return str(affection)
    elif mode == "text":
        return label if label else str(affection)
    else:  # both
        return f"{affection}（{label}）" if label else str(affection)


def get_time_segment(config) -> tuple:
    """计算当前时间区间，返回 (区间标识, 格式化文本, 时段名称)

    时段名称属于集合 {凌晨, 上午, 中午, 下午, 晚上, 深夜}，供精简模板 {time_period} 使用。
    """
    now = datetime.now()
    granularity = max(1, config.get("time_granularity", 30))
    total_minutes = now.hour * 60 + now.minute
    segment_index = total_minutes // granularity
    start_minutes = segment_index * granularity
    end_minutes = min(start_minutes + granularity, 24 * 60)

    start_h, start_m = divmod(start_minutes, 60)
    end_h, end_m = divmod(end_minutes, 60)

    # 时段描述
    period_map = [
        (0, "凌晨"),
        (6, "上午"),
        (12, "中午"),
        (14, "下午"),
        (18, "晚上"),
    ]
    time_period = "深夜"
    for threshold, label in period_map:
        if now.hour >= threshold:
            time_period = label

    template = config.get(
        "time_format_template", "{time_period}{start_h}:{start_m}-{end_h}:{end_m}"
    )
    formatted = safe_format(
        template,
        time_period=time_period,
        start_h=f"{start_h:02d}",
        start_m=f"{start_m:02d}",
        end_h=f"{end_h:02d}",
        end_m=f"{end_m:02d}",
    )

    return (f"{segment_index}", formatted, time_period)


def calculate_freeze_recovery(
    config, base_prob: float, cache_key: str, freeze_state: dict
) -> float:
    """计算冻结恢复后的实际回复概率"""
    freeze_info = freeze_state.get(cache_key)
    if not freeze_info:
        return base_prob

    freeze_start = freeze_info  # datetime
    now = datetime.now()
    freeze_duration = config.get("freeze_duration", 24.0)  # 小时
    recovery_rate = config.get("recovery_rate", 5.0)  # %/小时

    elapsed_hours = (now - freeze_start).total_seconds() / 3600

    if elapsed_hours < freeze_duration:
        # 仍在冻结期
        return 0.0

    # 冻结期结束，线性恢复
    recovery_hours = elapsed_hours - freeze_duration
    recovered_prob = (recovery_rate / 100.0) * recovery_hours

    # 不超过基础概率
    actual_prob = min(recovered_prob, base_prob)

    # 如果已恢复到基础概率，清除冻结状态
    if actual_prob >= base_prob:
        del freeze_state[cache_key]

    return actual_prob


def check_reply_probability(
    config, affection: int, cache_key: str, freeze_state: dict
) -> bool:
    """检查是否应该回复，返回 True 表示回复。仅在 affection < activation_threshold 时调用。"""
    activation_threshold = config.get("activation_threshold", 0)
    min_affection = config.get("affection_min", -100)
    min_prob = config.get("min_reply_probability", 0.0)

    # 线性插值：activation_threshold 处概率 1.0，min_affection 处概率 min_prob
    if affection <= min_affection:
        base_prob = min_prob
    elif affection >= activation_threshold:
        base_prob = 1.0
    else:
        ratio = (affection - min_affection) / (activation_threshold - min_affection)
        base_prob = min_prob + ratio * (1.0 - min_prob)

    # 冻结恢复计算
    actual_prob = calculate_freeze_recovery(config, base_prob, cache_key, freeze_state)

    # 概率判定
    result = random.random() < actual_prob

    # 如果基础概率为0且未在冻结中，记录冻结开始时间
    if base_prob <= 0 and cache_key not in freeze_state:
        freeze_state[cache_key] = datetime.now()

    return result


def check_rate_limit(config, group_id: str, rate_limit: dict) -> bool:
    """检查查看指令速率限制"""
    window = config.get("view_rate_limit_window", 5)
    max_count = config.get("view_rate_limit_max", 3)

    now = datetime.now()
    info = rate_limit.get(group_id)

    if not info:
        rate_limit[group_id] = {"count": 1, "window_start": now}
        return True

    elapsed = (now - info["window_start"]).total_seconds() / 60
    if elapsed > window:
        rate_limit[group_id] = {"count": 1, "window_start": now}
        return True

    if info["count"] >= max_count:
        return False

    info["count"] += 1
    return True


async def t2i_rank_render(config, tmpl: str, data: dict) -> str:
    """绕过 AstrBot render_custom_template，直接调 T2I API"""
    t2i_base = config.get("t2i_endpoint", "http://192.168.0.47:8999/text2img").rstrip(
        "/"
    )
    payload = {
        "tmpl": tmpl,
        "json": True,
        "tmpldata": data,
        "options": {
            "full_page": True,
            "type": "png",
            "viewport_width": 700,
            "viewport_height": 1,
        },
    }
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    connector = aiohttp.TCPConnector(ssl=ssl_context)
    async with aiohttp.ClientSession(trust_env=True, connector=connector) as session:
        async with session.post(f"{t2i_base}/generate", json=payload) as resp:
            if resp.status != 200:
                raise RuntimeError(f"T2I render failed: HTTP {resp.status}")
            ret = await resp.json()
            data = ret.get("data")
            if not isinstance(data, dict) or not data.get("id"):
                raise RuntimeError(f"T2I render returned unexpected shape: {ret}")
            return f"{t2i_base}/{data['id']}"
