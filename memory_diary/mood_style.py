"""从四轴强度生成日记文风。这里的快照是 0–1 或百分制，不是桌宠的 1–10 读数。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from math import isclose, isfinite
from typing import Literal


MoodAxis = Literal["joy", "anger", "sadness", "fear"]
IntensityTier = Literal["neutral", "mild", "moderate", "strong"]
_TIE_ORDER: tuple[MoodAxis, ...] = ("sadness", "anger", "fear", "joy")


@dataclass(frozen=True)
class MoodSnapshot:
    joy: float = 0.0
    anger: float = 0.0
    sadness: float = 0.0
    fear: float = 0.0
    updated_at: datetime | None = None


@dataclass(frozen=True)
class MoodStyleProfile:
    dominant_axis: MoodAxis | None
    secondary_axis: MoodAxis | None
    intensity: IntensityTier
    composite_key: str | None
    tone_label: str
    rhythm_rule: str
    focus_rule: str
    guardrail: str
    prompt_block: str


_NEUTRAL = MoodStyleProfile(None, None, "neutral", None, "平和", "", "", "", "")

# 每项依次是标签、句式、关注点、表达分寸。只有固定词典可以进入系统提示词。
_STYLES = {
    "joy": (
        "开心轻快",
        "句式轻快灵动，可用适量感叹号和温暖比喻，节奏明朗",
        "放大今天的小成就、用户的好习惯与值得期待的小事",
        "禁止堆砌颜文字或变成无脑捧场",
    ),
    "anger": (
        "有点烦躁",
        "句子干脆利落，允许克制的碎碎念或对事不对人的小吐槽",
        "记录让人不耐烦或觉得卡住的具体状况，语气略带锋芒",
        "严禁对用户人身攻击、说教或扭曲事实",
    ),
    "sadness": (
        "略带低落",
        "节奏放慢、多留白，语气温和略显失落或安静",
        "偏向内省、遗憾或对陪伴感的细腻感受",
        "避免过度丧气或编造未发生的负面事件",
    ),
    "fear": (
        "谨慎忐忑",
        "措辞偏小心，偶有自我确认的设问，语气略显紧绷",
        "对不确定性、容易出错的细节和待办叮嘱写得格外仔细",
        "不得夸大危机或对正常交互产生妄想",
    ),
    "fear+joy": (
        "雀跃又忐忑",
        "轻快中带一点小心翼翼的确认感，偶有“不知道这样好不好”式的轻声停顿",
        "既分享今天开心的收获，又会细心多叮嘱一两句怕遗漏的小事",
        "不要过度焦虑，保持整体温暖积极的底色",
    ),
    "anger+sadness": (
        "闷闷的委屈",
        "句式偏短、语气微冷或略带叹息，像在独自消化一点不甘心",
        "聚焦让自己觉得委屈或不顺心的瞬间，而非单纯发脾气",
        "严禁指责用户或拒记对话中的关键信息",
    ),
    "anger+joy": (
        "傲娇式吐槽",
        "表面像在轻哼挑刺或嘴硬吐槽，字里行间藏着掩饰不住的得意与开心",
        "先吐槽一个小插曲，再顺势记下值得高兴的成果或互动细节",
        "吐槽点到为止，避免变得尖锐或阴阳怪气",
    ),
    "fear+sadness": (
        "敏感而脆弱",
        "语速偏慢、留白较多，语气柔和但容易自我怀疑",
        "偏向记录对被遗忘、做不好的担忧，并在结尾给下一个自己温和打气",
        "避免陷入绝望自怜或编造不存在的悲惨经历",
    ),
    "joy+sadness": (
        "温柔的怀旧",
        "带着小确幸与淡淡感伤，句尾柔和有余韵",
        "适合写“虽然有点小遗憾，但今天整体还是很珍贵”的回望",
        "不要强行煽情，保持克制的散文感",
    ),
    "anger+fear": (
        "紧绷而戒备",
        "句子干脆紧凑、防备感偏强，少用软性语气词",
        "把不满和担忧转化为格外严谨、条理清晰的自我提醒",
        "不得夸大风险或对正常对话产生敌意",
    ),
}
_INTENSITY_RULES = {
    "mild": "轻微点缀（仅在开篇感想或结尾叮嘱带出 1 句情绪，其余保持平实）",
    "moderate": "中度染色（整体行文语气、句式节奏与主观评价明显贴合该情绪）",
    "strong": "强烈鲜明（情绪感染力明显，但仍需严格遵守下方的客观记录红线）",
}


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def build_mood_style_profile(
    snapshot: MoodSnapshot | None, now: datetime | None = None, half_life_hours: float = 6.0, *,
    gentle: bool = False,
) -> MoodStyleProfile:
    if snapshot is None:
        return _NEUTRAL
    values = {axis: getattr(snapshot, axis) for axis in _TIE_ORDER}
    if not all(isfinite(value) for value in values.values()):
        return _NEUTRAL
    scale = 100.0 if max(values.values()) > 1.0 else 1.0
    decay = 1.0
    if snapshot.updated_at is not None:
        if not isfinite(half_life_hours) or half_life_hours <= 0:
            raise ValueError("half_life_hours must be finite and positive")
        age = _utc(now or datetime.now(timezone.utc)) - _utc(snapshot.updated_at)
        decay = 0.5 ** (max(0.0, age.total_seconds()) / 3600 / half_life_hours)
    levels = {axis: min(1.0, max(0.0, value / scale)) * decay for axis, value in values.items()}
    first, second, *_ = sorted(_TIE_ORDER, key=levels.__getitem__, reverse=True)
    peak, runner_up = levels[first], levels[second]
    if peak < 0.25:
        return _NEUTRAL
    intensity: IntensityTier = "mild"
    if not gentle and peak >= 0.75:
        intensity = "strong"
    elif not gentle and peak >= 0.50:
        intensity = "moderate"
    gap = peak - runner_up
    composite = None
    close_axes = gap <= 0.20 or isclose(gap, 0.20, rel_tol=0, abs_tol=1e-15)
    if peak >= 0.35 and runner_up >= 0.30 and close_axes:
        composite = "+".join(sorted((first, second)))
    tone, rhythm, focus, guardrail = _STYLES[composite or first]
    block = (
        "【本次写作情绪基调（仅限表达染色）】\n"
        f"当前情绪状态：{tone}\n情绪影响强度：{_INTENSITY_RULES[intensity]}\n\n"
        f"风格约束：\n- 句式与口吻：{rhythm}\n- 叙事关注点：{focus}\n- 表达分寸：{guardrail}\n\n"
        "【客观记录红线（优先级高于情绪基调）】\n"
        "1. 保持约 70% 的理性记录与 30% 的情绪表达。情绪仅体现在开头、主观感受和结尾给下一个自己的私房话中。\n"
        "2. 素材中的用户画像、偏好习惯、显式交代与 [1][2] 注释里的客观事实必须完整准确，显式原话逐字保留。"
        "不可因心情漏记、曲解、编造事实或改变写作模式。无新对话的随笔不得新增用户事实。\n"
        "3. 正文不报告心情数值、系统标签或触发规则，自然写出感受即可。"
    )
    return MoodStyleProfile(
        first, second if composite else None, intensity, composite, tone, rhythm, focus, guardrail, block,
    )
