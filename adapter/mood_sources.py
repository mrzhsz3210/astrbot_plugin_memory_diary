"""读取当前 AstrBot 事件上的角色心情协作信号。只采纳启用插件的结构化标记。"""

from .companion_bridge import COMPANION_PLUGIN_ID


MOOD_SOURCES_EXTRA = "memory_diary.mood_sources.v1"
_COMPANION_CONTEXT = "_companion_v2_core_reply_context"


def _projected_role(prepared):
    """检查宿主已经向这个窗口公开的角色材料，包括扩展活动留下的心情。"""
    blocks = prepared.get("prompt_context_blocks")
    if not isinstance(blocks, (list, tuple)):
        return None
    role = None
    for block in blocks:
        materials = block.get("materials") if isinstance(block, dict) else None
        if not isinstance(materials, (list, tuple)):
            continue
        for item in materials:
            if not isinstance(item, dict) or item.get("kind") != "role_state":
                continue
            content = item.get("content")
            sim = content.get("simulation") if isinstance(content, dict) else None
            values = sim.get("values") if isinstance(sim, dict) else None
            if not isinstance(values, dict):
                continue
            mood = values.get("mood")
            if isinstance(mood, dict) and all(
                type(mood.get(axis)) is int and 1 <= mood[axis] <= 10 for axis in ("joy", "anger", "sorrow", "fear")
            ):
                return "primary"
            conditions = values.get("conditions")
            if isinstance(mood, str) and mood.strip():
                role = "influence"
            elif isinstance(conditions, (list, tuple)) and any(
                isinstance(condition, dict) and condition.get("kind") == "mood" for condition in conditions
            ):
                role = "influence"
    return role


def event_mood_sources(event, find_star):
    """返回各来源的优先级，或在陪伴宿主撤回、静默了本轮时返回 None。"""
    allowed = getattr(event, "plugins_name", None)

    def active(plugin_id):
        star = find_star(plugin_id)
        return star is not None and (
            allowed is None or "*" in allowed or plugin_id in allowed or getattr(star, "name", None) in allowed
        )

    sources = {}
    claims = event.get_extra(MOOD_SOURCES_EXTRA)
    if isinstance(claims, dict):
        for plugin_id, role in claims.items():
            if (isinstance(plugin_id, str) and 0 < len(plugin_id) <= 128
                    and role in ("primary", "influence") and active(plugin_id)):
                sources[plugin_id] = role

    state = event.get_extra(_COMPANION_CONTEXT)
    if isinstance(state, dict) and active(COMPANION_PLUGIN_ID):
        group = state.get("group_participation")
        if (any(state.get(key) is True for key in ("recall_aborted", "silent_suppressed", "soft_barge_in_aborted"))
                or isinstance(group, dict) and group.get("mode") == "skip"):
            return None
        prepared = state.get("prepared")
        if isinstance(prepared, dict):
            features = prepared.get("static_contract_features")
            projected = _projected_role(prepared)
            if (isinstance(features, dict) and features.get("mood") is True) or projected == "primary":
                sources[COMPANION_PLUGIN_ID] = "primary"
            elif projected == "influence" or prepared.get("_affect_turn_recorded") is True:
                sources.setdefault(COMPANION_PLUGIN_ID, "influence")
    return sources
