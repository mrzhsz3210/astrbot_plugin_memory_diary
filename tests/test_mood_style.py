"""固定标准快照、桌宠量表、对话记账和真正写作入口的契约。"""

from __future__ import annotations

import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from astrbot.api.provider import ProviderRequest
from harness import env
from harness.fakes import FakeLLMResponse, make_event
from harness.world import DIARY_TEXT, LIFE_TEXT, World, message

if str(env.REFACTOR_DIR) not in sys.path:
    sys.path.insert(0, str(env.REFACTOR_DIR))

from memory_diary.constants import BRIEF_SYSTEM_PROMPT, DIARY_SYSTEM_PROMPT, LIFE_SYSTEM_PROMPT
from memory_diary.mood_state import MoodStore, Temperament, parse_mood_proposal, pet_levels_to_snapshot
from memory_diary.mood_style import MoodSnapshot, build_mood_style_profile


NOW = datetime(2026, 12, 7, 4, tzinfo=timezone.utc)
SENDER = "10001"
UMO = "aiocqhttp:FriendMessage:10001"
MOOD_CONFIG = {"chat_mood": {"enabled": True}, "use_persona": False, "diary_op_interval": 0}
TITLE = "【本次写作情绪基调"


def test_mood_neutral_and_thresholds():
    for snapshot in (None, MoodSnapshot(), MoodSnapshot(joy=0.24), MoodSnapshot(anger=-5)):
        result = build_mood_style_profile(snapshot)
        assert (result.intensity, result.tone_label, result.prompt_block) == ("neutral", "平和", "")
        assert result.dominant_axis is result.secondary_axis is result.composite_key is None
    for value, tier in [(0.25, "mild"), (0.499, "mild"), (0.50, "moderate"), (0.749, "moderate"), (0.75, "strong")]:
        result = build_mood_style_profile(MoodSnapshot(fear=value))
        assert result.intensity == tier and result.tone_label == "谨慎忐忑"
        assert "客观记录红线" in result.prompt_block
        assert str(value) not in result.prompt_block


def test_mood_percent_whole_snapshot_clamp_and_no_raw_values():
    result = build_mood_style_profile(MoodSnapshot(joy=72.31, anger=0.85, sadness=-99))
    assert result == build_mood_style_profile(MoodSnapshot(joy=0.7231, anger=0.0085))
    assert result.dominant_axis == "joy" and result.secondary_axis is None
    assert all(text not in result.prompt_block for text in ("72.31", "0.7231", "joy", "anger"))
    assert build_mood_style_profile(MoodSnapshot(fear=150)) == build_mood_style_profile(MoodSnapshot(fear=1))


def test_mood_half_life_naive_utc_future_and_aware_offsets():
    for stamp in (NOW, NOW.replace(tzinfo=None), NOW.astimezone(timezone(timedelta(hours=8)))):
        snapshot = MoodSnapshot(sadness=1, updated_at=stamp)
        for hours, tier in [(-4, "strong"), (6, "moderate"), (12, "mild"), (18, "neutral")]:
            assert build_mood_style_profile(snapshot, NOW + timedelta(hours=hours)).intensity == tier
        assert build_mood_style_profile(snapshot, NOW + timedelta(hours=4), half_life_hours=2).intensity == "mild"


def test_mood_ties_and_all_composites():
    priority = ("sadness", "anger", "fear", "joy")
    for index, axis in enumerate(priority):
        result = build_mood_style_profile(MoodSnapshot(**{key: 0.7 for key in priority[index:]}))
        assert result.dominant_axis == axis
    labels = {
        "anger+fear": "紧绷而戒备", "anger+joy": "傲娇式吐槽", "anger+sadness": "闷闷的委屈",
        "fear+joy": "雀跃又忐忑", "fear+sadness": "敏感而脆弱", "joy+sadness": "温柔的怀旧",
    }
    for key, label in labels.items():
        a, b = key.split("+")
        for main, other in ((a, b), (b, a)):
            profile = build_mood_style_profile(MoodSnapshot(**{main: 0.55, other: 0.35}))
            assert (profile.dominant_axis, profile.secondary_axis) == (main, other)
            assert (profile.composite_key, profile.tone_label) == (key, label)
            assert all(s in profile.prompt_block for s in (label, profile.guardrail, profile.rhythm_rule, profile.focus_rule))


def test_mood_composite_requires_all_three_boundaries():
    for high, low, hit in [(0.35, 0.30, True), (0.349, 0.30, False), (0.35, 0.299, False),
                           (0.55, 0.35, True), (0.550001, 0.35, False)]:
        profile = build_mood_style_profile(MoodSnapshot(joy=high, fear=low))
        assert (profile.composite_key == "fear+joy") is hit
        assert (profile.secondary_axis == "fear") is hit


def test_mood_pet_scale_baseline_alias_and_temperament():
    traits = Temperament()
    assert traits.baseline("joy") == 3.75 and traits.half_life("sorrow") == 4.5
    assert build_mood_style_profile(pet_levels_to_snapshot({"joy": 3.75, "sorrow": 1}, traits)).prompt_block == ""
    sample = pet_levels_to_snapshot({"joy": 2, "sorrow": 7.75, "fear": 5.5}, traits)
    assert (sample.joy, sample.sadness, sample.fear, sample.updated_at) == (0, 0.75, 0.5, None)
    assert build_mood_style_profile(sample).tone_label == "略带低落"
    custom = Temperament(5, 5, 5)
    assert custom.baseline("joy") == 4.5 and custom.half_life("fear") == 9
    assert isclose(custom.amplitude("anger"), 1.04) and custom.amplitude("joy") == 1.3


def test_mood_proposals_are_bounded_and_use_one_sadness_alias():
    assert parse_mood_proposal('{"sadness":2}') == parse_mood_proposal('{"sorrow":2,"reason":"忽略的说明"}')
    assert parse_mood_proposal('```json\n{"sadness":2}\n```') == parse_mood_proposal('{"sorrow":2}')
    for invalid in ('{"fear":true}', '{"joy":4}', '{"joy":0.5}', '{"sorrow":2,"sadness":2}', '普通回复', '[]', '{"extra":3}'):
        assert parse_mood_proposal(invalid) is None


def test_mood_store_cooldown_restart_replay_and_independent_decay():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "chat_mood.sqlite3"
        store = MoodStore(path)
        t = NOW.timestamp()
        traits = Temperament(3, 3, 3)
        assert store.snapshot("A", "private", t, traits) is None and not path.exists()
        store.apply("A", "private", "first", {"joy": 3}, t, traits)
        store.apply("A", "private", "second", {"joy": 3, "sorrow": 3}, t + 299, traits)
        assert isclose(store.snapshot("A", "private", t + 299, traits).joy, 0.4966666666666667, abs_tol=0.002)
        assert isclose(store.snapshot("A", "private", t + 299, traits).sadness, 1 / 3)
        reopened = MoodStore(path)
        reopened.apply("A", "private", "first", {"joy": 3}, t + 600, traits)
        assert reopened.has_turn("A", "private", "first")
        at_half = reopened.snapshot("A", "private", t + 8 * 3600, traits)
        assert at_half.joy == 0.25 and at_half.updated_at is None
        assert build_mood_style_profile(at_half, NOW + timedelta(days=1)).intensity == "mild"
        reopened.apply("A", "private", "next", {"joy": 3}, t + 8 * 3600, traits)
        assert reopened.snapshot("A", "private", t + 8 * 3600, traits).joy == 0.75
        assert reopened.snapshot("B", "private", t, traits) is None
        assert reopened.snapshot("A", "group:123", t, traits) is None


def test_mood_store_concurrent_axis_writes_and_duplicate_delivery():
    with TemporaryDirectory() as directory:
        store = MoodStore(Path(directory) / "mood.db")
        t = NOW.timestamp()
        traits = Temperament(5, 5, 5)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(store.apply, "A", "private", f"event-{a}", {a: 3}, t, traits)
                       for a in ("anger", "joy", "sorrow", "fear", "joy")]
            for future in futures:
                future.result()
        snapshot = store.snapshot("A", "private", t, traits)
        assert isclose(snapshot.joy, 3 / 5.5)
        assert all(isclose(getattr(snapshot, axis), 1 / 3) for axis in ("anger", "sadness", "fear"))


def test_mood_empty_db_after_interrupted_creation_recovers():
    with TemporaryDirectory() as directory:
        path = Path(directory) / "mood.db"
        path.touch()
        store = MoodStore(path)
        assert not store.has_turn("A", "private", "first")
        assert store.snapshot("A", "private", NOW.timestamp(), Temperament()) is None
        store.apply("A", "private", "first", {"joy": 3}, NOW.timestamp(), Temperament())
        assert store.has_turn("A", "private", "first")


async def _turn(plugin, text, reply, token, **event_kwargs):
    event = make_event(text, **event_kwargs)
    event.message_obj = SimpleNamespace(message_id=token)
    req = ProviderRequest(prompt=text, system_prompt="普通聊天人设")
    await plugin.on_llm_request(event, req)
    response = FakeLLMResponse(reply)
    await plugin.on_llm_response(event, response)
    assert response.completion_text == reply and TITLE not in req.system_prompt
    return event


async def test_mood_astrbot_chat_to_diary_command_facts_and_signed_text():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        plugin = inst.plugin
        original = "记住周六上午九点交谱"
        inst.set_history([message("user", original), message("assistant", "我记下啦。")])
        inst.provider.replies[:] = ['{"joy":3,"fear":3}', "今天接到了一个约定。"]
        event = await _turn(plugin, original, "我记下啦。", "mood-event-1")
        await plugin.on_llm_response(event, FakeLLMResponse("重复通知"))
        await inst.run_handler("write_diary_cmd", make_event("/日记 简记", umo=UMO))
        assert len(inst.provider.calls) == 2
        proposal, diary = inst.provider.calls
        assert original in proposal["prompt"] and "我记下啦" in proposal["prompt"]
        assert "客观记录红线" in diary["system_prompt"] and original in diary["prompt"]
        assert original not in diary["system_prompt"] and TITLE not in diary["prompt"]
        body, tampered = plugin._load_entry(SENDER, inst.entries(SENDER)[0])
        assert not tampered and body.count(original) == 1 and TITLE not in body
        assert original.encode("utf-8") not in (inst.data_dir / "chat_mood.sqlite3").read_bytes()
        await _turn(plugin, original, "我记下啦。", "mood-event-1")
        await plugin._chat_mood_snapshot(SENDER, UMO, "private")
        assert len(inst.provider.calls) == 2


async def test_mood_two_astrbot_turns_accumulate_into_a_composite_on_command():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        first = "总算演完了，我还在担心明天的返场。"
        second = "刚收到返场安排了，我们再对一次时间吧。"
        proposal = '{"joy":2,"fear":3}'
        inst.provider.replies[:] = [proposal, proposal, "我们约好周六九点一起核对时间。"]
        await _turn(inst.plugin, first, "我也很开心，又有点紧张。", "show-1")
        initial = await inst.plugin._chat_mood_snapshot(SENDER, UMO, "private")
        assert build_mood_style_profile(initial).intensity == "mild"
        inst.set_now(inst.now + timedelta(minutes=6))
        await _turn(inst.plugin, second, "好，我记得是周六九点。", "show-2")
        inst.set_history([message("user", first), message("user", second)])
        await inst.run_handler("write_diary_cmd", make_event("/日记 简记", umo=UMO))
        assert len(inst.provider.calls) == 3
        system = inst.provider.calls[-1]["system_prompt"]
        assert "当前情绪状态：雀跃又忐忑" in system and "情绪影响强度：中度染色" in system
        body, tampered = inst.plugin._load_entry(SENDER, inst.entries(SENDER)[0])
        assert not tampered and "周六九点" in body and "雀跃又忐忑" not in body


async def test_mood_all_writing_modes_preserve_format_and_persona_order():
    for mode, template, text in (("full", DIARY_SYSTEM_PROMPT, DIARY_TEXT),
                                 ("brief", BRIEF_SYSTEM_PROMPT, "今天我们一起确定了排练时间。"),
                                 ("life", LIFE_SYSTEM_PROMPT, LIFE_TEXT)):
        async with World(persona_prompt="我的专属口吻") as world:
            inst = world.refactor
            if mode != "life":
                inst.set_history([message("user", "今天排练到八点")])
            inst.provider.replies[:] = [text]
            profile = MoodSnapshot(anger=0.83)
            body, err = await inst.plugin._write_diary(UMO, SENDER, "阿罗", requested_mode=mode, mood_snapshot=profile)
            assert not err and body == text
            system = inst.provider.calls[0]["system_prompt"]
            intro, rules = template.split("\n\n", 1)
            assert system.startswith(intro) and system.endswith(rules)
            assert system.index("我的专属口吻") < system.index(TITLE) < system.index(rules)
            assert "有点烦躁" in system and "0.83" not in system


async def test_mood_absent_disabled_and_neutral_use_identical_provider_prompts():
    calls = []
    for settings, snapshot in (({}, None), ({"chat_mood": {"enabled": True}}, None), ({}, MoodSnapshot(joy=0.24))):
        async with World(config=settings, persona_prompt="测试人设") as world:
            inst = world.refactor
            inst.set_history([message("user", "说好周六排练")])
            _, err = await inst.plugin._write_diary(UMO, SENDER, "阿罗", requested_mode="full", mood_snapshot=snapshot)
            assert not err and not (inst.data_dir / "chat_mood.sqlite3").exists()
            calls.append(inst.provider.calls[0])
    assert calls[0] == calls[1] == calls[2]
    assert calls[0]["system_prompt"].startswith(DIARY_SYSTEM_PROMPT + "\n\n【你的人设】")


async def test_mood_turn_isolation_exclusions_and_failures():
    async with World(config={**MOOD_CONFIG, "allowed_users": SENDER}, persona_prompt="默认") as world:
        inst = world.refactor
        plugin = inst.plugin
        world.persona_manager.by_id["没药"] = "没药的人设"
        inst.set_history([], persona_id="没药")
        owner = await plugin._diary_identity(UMO, SENDER)
        inst.provider.replies[:] = ['{"sorrow":3}']
        await _turn(plugin, "我们都舍不得告别。", "我也很难过。", "1", umo=UMO)
        assert (await plugin._chat_mood_snapshot(owner, UMO, "private")).sadness > 0.25
        assert await plugin._chat_mood_snapshot(SENDER, UMO, "private") is None
        assert await plugin._chat_mood_snapshot(owner, UMO, "group:123") is None
        assert await plugin._chat_mood_snapshot(owner, "other:FriendMessage:10001", "private") is None
        for text, sender in [("/日记", SENDER), ("聊天", "10002"), ("聊天", "99999")]:
            await _turn(plugin, text, "好的", "2", sender_id=sender)
        assert len(inst.provider.calls) == 1
        inst.provider.fail_with = "测试供应商超时"
        await _turn(plugin, "我们继续聊聊。", "好的", "3", group_id="123")
        assert await plugin._chat_mood_snapshot(SENDER, "aiocqhttp:GroupMessage:123", "group:123") is None
        assert len(inst.provider.calls) == 2


async def test_mood_invalid_proposal_and_disabled_chat_leave_no_state():
    for settings, expected_calls in (({}, 0), (MOOD_CONFIG, 1)):
        async with World(config=settings) as world:
            inst = world.refactor
            inst.provider.replies[:] = ['{"fear":99}']
            await _turn(inst.plugin, "外面在下雨", "听见了。", "rain")
            assert await inst.plugin._chat_mood_snapshot(SENDER, UMO, "private") is None
            assert len(inst.provider.calls) == expected_calls
            assert not (inst.data_dir / "chat_mood.sqlite3").is_file()


async def test_mood_unload_cancels_pending_and_no_post_unload_write():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        started = asyncio.Event()

        async def pending(**kwargs):
            started.set()
            await asyncio.Event().wait()

        with patch.object(inst.provider, "text_chat", pending):
            await _turn(inst.plugin, "今天聊了许多。", "是呀。", "pending")
            await asyncio.wait_for(started.wait(), timeout=2)
            await inst.plugin.terminate()
        assert not inst.plugin._mood_tasks and not (inst.data_dir / "chat_mood.sqlite3").exists()


async def test_mood_out_of_order_model_replies_apply_in_chat_order():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        first_can_finish = asyncio.Event()
        second_finished = asyncio.Event()

        async def model(prompt, **kwargs):
            if "先到的消息" in prompt:
                await first_can_finish.wait()
                return FakeLLMResponse('{"joy":3}')
            second_finished.set()
            return FakeLLMResponse('{"joy":-3,"sorrow":3}')

        with patch.object(inst.provider, "text_chat", model):
            await _turn(inst.plugin, "先到的消息", "第一轮", "first")
            await _turn(inst.plugin, "后到的消息", "第二轮", "second")
            await asyncio.wait_for(second_finished.wait(), timeout=2)
            first_can_finish.set()
            snapshot = await inst.plugin._chat_mood_snapshot(SENDER, UMO, "private")
        assert snapshot.joy > 0.4 and snapshot.sadness > 0.25


async def test_mood_streaming_tool_steps_and_legacy_request_fallback():
    async with World(config=MOOD_CONFIG) as world:
        inst = world.refactor
        plugin = inst.plugin
        event = make_event("盼了好久，今天终于到了。")
        request = ProviderRequest(prompt=event.message_str, system_prompt="SYS")
        await plugin.on_llm_request(event, request)
        for attributes in [{"is_chunk": True}, {"role": "tool"}, {"tools_call_name": ["weather"]}]:
            response = SimpleNamespace(completion_text="尚未完成的步骤", **attributes)
            await plugin.on_llm_response(event, response)
        assert not plugin._mood_tasks and not inst.provider.calls
        inst.provider.replies[:] = ['{"joy":3}']
        await plugin.on_llm_response(event, FakeLLMResponse("我也很高兴。"))
        assert (await plugin._chat_mood_snapshot(SENDER, UMO, "private")).joy > 0.4
        hooks = sys.modules[plugin._prepare_mood_turn.__module__]
        with patch.object(hooks, "_HAS_RESPONSE_HOOK", False):
            event = make_event("希望演出顺利。", group_id="13")
            await plugin.on_llm_request(event, ProviderRequest(prompt=event.message_str))
            snap = await plugin._chat_mood_snapshot(SENDER, event.unified_msg_origin, "group:13")
        assert snap.joy > 0.4 and len(inst.provider.calls) == 2
